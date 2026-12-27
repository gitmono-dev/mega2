"""In-memory DL-21 preflight doubles. Not shipped in deploy-local.sh."""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

_SCRIPTS = str(Path(__file__).resolve().parents[1])
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)
from deploy_local.py.updater import UpdateError, parse_pg_dsn

OLD_IMAGE = "sha256:" + ("b" * 64)
CANDIDATE_IMAGE = "sha256:" + ("a" * 64)
CANDIDATE_DIGEST = "a" * 64
FORBIDDEN_CHECK_VERBS = {"tag", "pull", "update", "stop", "start", "rm", "run", "rmi"}

def make_container(name, running=True, restart_policy="unless-stopped", image_id=None, existed=True):
    image_id = image_id or OLD_IMAGE
    return {
        "name": name,
        "id": "cid-" + name,
        "image": "genedna/mega2:" + name,
        "image_id": image_id,
        "old_image_id": image_id,
        "existed": existed,
        "running": running,
        "was_running": running,
        "restart_policy": restart_policy,
        "restart_count": 0,
        "exit_code": 0,
        "started_at": "2026-12-17T00:00:00Z",
        "state": "running" if running else "exited",
        "status": "Up" if running else "Exited",
        "repo": "genedna/mega2",
        "repo_digest": "sha256:" + ("c" * 64),
        "tag": "genedna/mega2:1.4.0",
    }


def base_spec(**overrides):
    official = "services:\n  mega2:\n    image: genedna/mega2:1.4.0\n"
    spec = {
        "project": "mega2",
        "mode": "megaui",
        "tx_id": "tx001",
        "delta": 0,
        "control_role": "mega_admin",
        "managed_roles": ["mega_app"],
        "managed_dbs": ["mega", "megaui"],
        "apply_order": ["mega", "megaui"],
        "unrelated_db": "B",
        "compose_version": "2.29.0",
        "external_admin_urls": {
            "storage-only": "postgresql://mega_admin@db.internal:5432/postgres",
            "megaui": "postgresql://mega_admin@db.internal:5432/postgres",
        },
        "business_dsn": "postgresql://mega_app@db.internal:5432/mega?application_name=app",
        "migrator_dsn": "postgresql://migrator@db.internal:5432/mega?application_name=migrator",
        "external_mega2_migrator_url": None,
        "needs_mega2_migration": False,
        "needs_website_db_init_change": False,
        "evidence": "stamp_match",
        "website_evidence": "stamp_match",
        "dep_dl_07": False,
        "needs_rebind": False,
        "physical_binding": False,
        "bridge_recorded": "172.18.0.2",
        "bridge_live": "172.18.0.2",
        "pg_identity_recorded": "1",
        "pg_identity_live": "1",
        "target_server_address": "10.0.0.8",
        "generation": 3,
        "release_evidence": [{"mega2": "1.4.0", "megaui": "1.4.0"}],
        "registry_kind": "public",
        "repo": "genedna/mega2",
        "old_image_id": OLD_IMAGE,
        "candidate_image_id": CANDIDATE_IMAGE,
        "candidate_digest": CANDIDATE_DIGEST,
        "pg_image": "genedna/postgres@sha256:" + ("d" * 64),
        "helper_image": "genedna/website-db-init@sha256:" + ("e" * 64),
        "tables": {"mega": ["items"], "megaui": ["pages"]},
        "sequences": {"mega": ["items_id_seq"], "megaui": ["pages_id_seq"]},
        "official_compose": official,
        "compose_baseline_sha256": hashlib.sha256(official.encode("utf-8")).hexdigest(),
        "local_override": "",
        "migrator_supported": False,
    }
    spec.update(overrides)
    if "services" not in overrides:
        spec["services"] = [make_container("mega2", image_id=spec["old_image_id"])]
    return spec


def open_world(**overrides):
    spec = base_spec(**overrides)
    docker = InMemoryDocker()
    docker.seed(spec)
    pg = InMemoryPg()
    pg.unrelated_db = spec["unrelated_db"]
    for db in spec["managed_dbs"]:
        pg.datacl.setdefault(db, "{mega_app=c/mega_admin}")
    pg.datacl.setdefault(spec["unrelated_db"], "{public=c/postgres}")
    return spec, docker, pg


class InMemoryDocker:
    """In-memory docker double.

    Service containers stay keyed by compose name and answer the three-field
    inspect payload used by later update cards. Authority and lock containers
    speak the Docker CLI JSON that ``manifest.DockerClient`` returns.
    """

    AUTH_LABELS = (
        "com.mega2.deployment_id",
        "com.mega2.authority_root",
        "com.mega2.project",
        "com.mega2.authority_schema",
    )

    def __init__(self):
        self.calls = []
        self.containers = {}
        self.images = set()
        self.tags = {}
        self.latest_mutations = []
        self.help_text = "--target-server-address\n--pull never\n"
        self.pull_fail = False
        self.volumes = {}
        self.authority = {}
        self.authority_by_id = {}
        self.image_refs = {}
        self._id_counter = 0
        for ref in (
            "nginx:stable-alpine",
            "redis:8.10.1-alpine3.23",
            "postgres:18.7-alpine3.24",
            "genedna/mega2:latest",
        ):
            self.add_image_ref(ref)

    def _next_id(self):
        self._id_counter += 1
        return hashlib.sha256(("inmem-%d" % self._id_counter).encode("utf-8")).hexdigest()

    def add_image_ref(self, ref, image_id=None):
        image_id = image_id or ("sha256:" + hashlib.sha256(str(ref).encode("utf-8")).hexdigest())
        self.image_refs[str(ref)] = image_id
        self.images.add(image_id)
        return image_id

    def seed(self, spec):
        for svc in spec["services"]:
            self.containers[svc["name"]] = json.loads(json.dumps(svc))
            for key in ("image_id", "old_image_id"):
                if svc.get(key):
                    self.images.add(svc[key])
        if spec.get("candidate_image_id"):
            self.images.add(spec["candidate_image_id"])

    def seed_v1_anchors(self, project, deployment_id, authority_root):
        labels = {
            "com.mega2.deployment_id": str(deployment_id),
            "com.mega2.authority_root": str(authority_root),
            "com.mega2.project": str(project),
            "com.mega2.authority_schema": "1",
        }
        vol = "mega2-auth-" + str(project)
        self.volumes[vol] = {"Name": vol, "Labels": dict(labels)}
        cid = self._next_id()
        image = self.image_refs.get("nginx:stable-alpine")
        container = {
            "Id": cid,
            "Name": "/" + vol,
            "Image": image,
            "Config": {"Image": "nginx:stable-alpine", "Labels": dict(labels)},
            "State": {"Running": True},
            "HostConfig": {"RestartPolicy": {"Name": "always"}},
            "Mounts": [{"Type": "volume", "Name": vol, "RW": False}],
        }
        self.authority[vol] = container
        self.authority_by_id[cid] = container
        return cid

    def has_image(self, image_id):
        return image_id in self.images or image_id in self.image_refs or image_id in self.tags.values()

    def run(self, argv=None, *extra):
        if argv is None:
            parts = list(extra)
        elif isinstance(argv, (list, tuple)):
            parts = list(argv) + list(extra)
        else:
            parts = [argv] + list(extra)
        parts = [str(part) for part in parts]
        self.calls.append(parts)
        return self._dispatch(parts)

    def _find_authority(self, ref):
        if ref in self.authority:
            return self.authority[ref]
        if ref in self.authority_by_id:
            return self.authority_by_id[ref]
        for container in self.authority.values():
            if container.get("Id") == ref or str(container.get("Name") or "").lstrip("/") == ref:
                return container
        return None

    def _labels_from_argv(self, parts):
        labels = {}
        for index, item in enumerate(parts):
            if item == "--label" and index + 1 < len(parts):
                key, _, value = parts[index + 1].partition("=")
                labels[key] = value
        return labels

    def _dispatch(self, parts):
        if not parts:
            return 1, "", "empty"
        cmd = parts[0]
        if cmd in ("--help", "help") or "--help" in parts:
            return 0, self.help_text, ""
        if cmd == "pull":
            ref = parts[-1]
            if ref.endswith(":latest") or "@sha256:" not in ref:
                self.latest_mutations.append(list(parts))
            if self.pull_fail or "@sha256:" not in ref:
                return 1, "", "pull failed"
            image_id = "sha256:" + ref.split("@sha256:")[-1]
            self.images.add(image_id)
            return 0, image_id, ""
        if cmd == "tag":
            src, dst = parts[1], parts[2]
            if dst.endswith(":latest") or src.endswith(":latest"):
                self.latest_mutations.append(list(parts))
            image_id = "sha256:" + src.split("@sha256:")[-1] if "@sha256:" in src else src
            self.tags[dst] = image_id
            self.images.add(image_id)
            return 0, "", ""
        if cmd == "update" and len(parts) >= 3 and parts[1].startswith("--restart="):
            name = parts[-1]
            if name not in self.containers:
                return 1, "", "no such container"
            self.containers[name]["restart_policy"] = parts[1].split("=", 1)[1]
            return 0, "", ""
        if cmd == "stop":
            name = parts[-1]
            auth = self._find_authority(name)
            if auth is not None:
                auth["State"]["Running"] = False
                return 0, "", ""
            if name not in self.containers:
                return 1, "", "no such container"
            self.containers[name]["running"] = False
            self.containers[name]["state"] = "exited"
            self.containers[name]["status"] = "Exited"
            return 0, "", ""
        if cmd == "start":
            name = parts[-1]
            auth = self._find_authority(name)
            if auth is not None:
                auth["State"]["Running"] = True
                return 0, name, ""
            if name not in self.containers:
                return 1, "", "no such container"
            self.containers[name]["running"] = True
            self.containers[name]["state"] = "running"
            self.containers[name]["status"] = "Up"
            return 0, "", ""
        if cmd == "inspect":
            name = parts[-1]
            auth = self._find_authority(name)
            if auth is not None:
                return 0, json.dumps([auth]), ""
            container = self.containers.get(name)
            if container is None:
                return 1, "", "no such container"
            payload = {
                "running": container["running"],
                "restart_policy": container["restart_policy"],
                "status": container["status"],
            }
            return 0, json.dumps(payload), ""
        if cmd == "volume" and len(parts) >= 3 and parts[1] == "inspect":
            volume = self.volumes.get(parts[2])
            if volume is None:
                return 1, "", "no such volume"
            return 0, json.dumps([volume]), ""
        if cmd == "volume" and len(parts) >= 3 and parts[1] == "create":
            name = parts[parts.index("--name") + 1] if "--name" in parts else parts[-1]
            labels = self._labels_from_argv(parts)
            self.volumes[name] = {"Name": name, "Labels": labels}
            return 0, name + "\n", ""
        if cmd == "images":
            refs = list(self.tags) + list(self.image_refs)
            return 0, "\n".join(refs) + ("\n" if refs else ""), ""
        if cmd == "image" and len(parts) >= 3 and parts[1] == "inspect":
            image_id = parts[2]
            if image_id in self.image_refs:
                resolved = self.image_refs[image_id]
                return 0, json.dumps([{"Id": resolved, "RepoTags": [image_id]}]), ""
            if image_id in self.images or image_id in self.tags.values():
                return 0, json.dumps({"Id": image_id}), ""
            return 1, "", "no such image"
        if cmd == "image" and len(parts) >= 3 and parts[1] == "pull":
            self.add_image_ref(parts[2])
            return 0, "", ""
        if cmd == "rm":
            target = parts[-1]
            auth = self._find_authority(target)
            if auth is not None:
                name = str(auth.get("Name") or "").lstrip("/")
                self.authority.pop(name, None)
                self.authority_by_id.pop(auth.get("Id"), None)
                return 0, target, ""
            self.containers.pop(target, None)
            return 0, "", ""
        if cmd == "rmi":
            self.tags.pop(parts[-1], None)
            return 0, "", ""
        if cmd == "run":
            if "--name" in parts:
                name = parts[parts.index("--name") + 1]
                if name.startswith("mega2-lock-") or name.startswith("mega2-auth-"):
                    cid = self._next_id()
                    image = parts[parts.index("--entrypoint") + 2] if "--entrypoint" in parts else "nginx:stable-alpine"
                    labels = self._labels_from_argv(parts)
                    mounts = []
                    if "--mount" in parts:
                        spec = parts[parts.index("--mount") + 1]
                        fields = dict(item.partition("=")[0:3:2] for item in spec.split(","))
                        if fields.get("type") == "volume":
                            mounts.append({"Type": "volume", "Name": fields.get("source", ""), "RW": False})
                    container = {
                        "Id": cid,
                        "Name": "/" + name,
                        "Image": self.image_refs.get(image, image),
                        "Config": {"Image": image, "Labels": labels},
                        "State": {"Running": True},
                        "HostConfig": {"RestartPolicy": {"Name": "always"}},
                        "Mounts": mounts,
                    }
                    self.authority[name] = container
                    self.authority_by_id[cid] = container
                    return 0, cid + "\n", ""
                self.containers.setdefault(name, make_container(name))
            return 0, "", ""
        return 1, "", "unsupported"


class InMemoryPg:
    def __init__(self):
        self.queries = []
        self.rolsuper = False
        self.rolcreaterole = True
        self.signal_backend = True
        self.direct_connect = True
        self.connect_deny = set()
        self.prepared = 0
        self.datacl = {}
        self.db_settings = {}
        self.db_dependencies = {}
        self.role_connlimits = {"mega_app": -1}
        self.schema_table_acl = {}
        self.postgres_acl = "{=c/postgres}"
        self.postgres_acl_writes = 0
        self.postgres_acl_flip = False
        self.sequence_priv = True
        self.create_priv = True
        self.rls_flip = False
        self.rls_reads = 0
        self.foreign_roles = False
        self.foreign_sessions = False
        self.b_connect = False
        self.public_connect = False
        self.inherited_connect = False
        self.schema_create = True
        self.dict_rows = False
        self.empty_rows = False
        self.malformed_rows = False
        self.raise_query = None
        self.unreachable = False
        self.role_oids = {"mega_admin": 10, "migrator": 11, "mega_app": 12, "postgres": 1}
        self.revoked = set()
        self.revokes = []
        self.grants = []
        self.connected_roles = ["mega_admin", "migrator"]
        self.writers = ["mega_app"]
        self.terminated = []
        self.host_15433 = True
        self.rustfs_writable = True
        self.db_b_writable = True
        self.unrelated_db = "B"
        self.members = []
        self.superuser_roles = set()
        self.unreachable_hosts = set()
        self.migrator_probes = []
        self.query_database = None
        self.schema_deny = set()
        self.current_role = "mega_admin"
        self.current_db = "postgres"
        self.extra_databases = {}
        self.access_share = []
        self.saved_outbox = [("outbox-row",)]
        self.outbox = [("outbox-row",)]
        self.production_open = False
        self.production_opens = 0
        self.production_restores = 0

    def execute(self, sql, params=None):
        self._apply(sql, params)
        return []

    def query(self, sql, params=None):
        return self._apply(sql, params)

    def can_connect(self, role, db):
        if self.unreachable:
            return False
        if db == self.unrelated_db:
            return self.db_b_writable and db not in self.revoked
        if role in self.connected_roles:
            return True
        if db in self.revoked:
            return False
        return True

    def migrator_connect(self, dsn):
        """Read-only factory scoped to the full migrator DSN."""
        self.migrator_probes.append(dsn)
        parsed = parse_pg_dsn(dsn)
        if self.unreachable or parsed["host"] in self.unreachable_hosts:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "external_mega2_migrator_url is unreachable")
        return _MigratorSession(self, parsed)

    def query_in(self, database, sql, params=None):
        previous = self.query_database
        self.query_database = database
        try:
            return self.query(sql, params)
        finally:
            self.query_database = previous

    def _shape(self, rows, keys):
        if self.empty_rows:
            return []
        if self.malformed_rows:
            return [[{}]]
        shaped = []
        for row in rows:
            values = list(row) if isinstance(row, (list, tuple)) else [row]
            if self.dict_rows:
                shaped.append({keys[i]: values[i] for i in range(min(len(keys), len(values)))})
            else:
                shaped.append(values)
        return shaped

    def _apply(self, sql, params):
        params = list(params or [])
        self.queries.append((sql, params))
        if self.raise_query is not None:
            raise self.raise_query
        if "REVOKE CONNECT" in sql:
            db = params[0] if params else ""
            if db != self.unrelated_db:
                self.revoked.add(db)
            self.revokes.append(db)
            return []
        if "GRANT CONNECT" in sql:
            db = params[0] if params else ""
            self.revoked.discard(db)
            self.grants.append(db)
            return []
        if "pg_terminate_backend" in sql:
            self.terminated.extend(self.writers)
            self.writers = []
            return []
        if "ACCESS SHARE" in sql or sql.startswith("LOCK TABLE"):
            self.access_share.append(params)
            return []
        if "current_user AS role" in sql:
            return self._shape([[self.current_role, self.query_database or self.current_db]], ["role", "db"])
        if "FROM pg_catalog.pg_database d" in sql and "pg_get_userbyid(d.datdba)" in sql:
            names = ["postgres"] + sorted(set(self.datacl) | set(self.extra_databases))
            rows = []
            for name in names:
                acl = self.datacl.get(name)
                if name == self.unrelated_db and self.b_connect:
                    acl = "{mega_app=c/postgres}"
                owner = self.extra_databases.get(name, "postgres")
                rows.append([name, 1, owner, acl])
            return self._shape(rows, ["db", "db_oid", "owner", "datacl"])
        if "pg_auth_members" in sql and "AS parent" in sql:
            rows = []
            if self.foreign_roles:
                rows.append(["mega_app", "foreign_login", False, True])
            for item in self.members:
                rows.append([
                    item.get("parent"),
                    item.get("member"),
                    bool(item.get("admin")),
                    item.get("inherit", True),
                ])
            return self._shape(rows, ["parent", "member", "admin", "inherit"])
        if "rolsuper AS rolsuper" in sql and "pg_catalog.pg_roles" in sql:
            role = params[0] if params else ""
            if role and role not in self.role_oids and role != "mega_admin":
                return self._shape([], ["rolsuper"])
            flag = bool(self.rolsuper or role in self.superuser_roles)
            return self._shape([[flag]], ["rolsuper"])
        if sql.startswith("SELECT oid AS oid FROM pg_catalog.pg_roles"):
            role = params[0] if params else ""
            oid = self.role_oids.get(role)
            if oid is None:
                return self._shape([], ["oid"])
            return self._shape([[oid]], ["oid"])
        if sql.startswith("SELECT rolname AS role FROM pg_catalog.pg_roles"):
            oid = params[0] if params else None
            for name, value in self.role_oids.items():
                if value == oid:
                    return self._shape([[name]], ["role"])
            return self._shape([], ["role"])
        if "rolsuper" in sql:
            return [[self.rolsuper]]
        if "rolcreaterole" in sql:
            role = params[0] if params else ""
            if "pg_catalog.pg_roles" in sql or "pg_roles" in sql:
                if role and role not in self.role_oids and role not in ("mega_admin",):
                    return self._shape([], ["rolcreaterole"])
                return self._shape([[self.rolcreaterole]], ["rolcreaterole"])
            return [[self.rolcreaterole]]
        if "pg_signal_backend" in sql:
            if "pg_catalog" in sql or "AS signal" in sql or self.dict_rows or self.empty_rows or self.malformed_rows:
                return self._shape([[self.signal_backend]], ["signal"])
            return [[self.signal_backend]]
        if "direct_oids" in sql or ("aclexplode" in sql and "CONNECT" in sql):
            db = params[-1] if params else ""
            role = params[0] if params else ""
            role_oid = self.role_oids.get(role, 0)
            public = bool(self.public_connect)
            oids = []
            if self.direct_connect and not self.inherited_connect and role not in self.connect_deny:
                oids = [self.role_oids.get("mega_admin", 10), self.role_oids.get("migrator", 11)]
                if role_oid and role_oid not in oids:
                    oids.append(role_oid)
            return self._shape([[db, public, oids, role_oid]], ["db", "public_connect", "direct_oids", "role_oid"])
        if "has_schema_privilege" in sql and "CREATE" in sql:
            role = params[0] if params else ""
            denied = (self.query_database, role) in self.schema_deny
            return self._shape([[bool(self.schema_create) and not denied]], ["create_priv"])
        if "has_database_privilege" in sql and "CONNECT" in sql:
            return [[self.direct_connect]]
        if "pg_prepared_xacts" in sql:
            return [[self.prepared]]
        if "has_sequence_privilege" in sql:
            return [[self.sequence_priv]]
        if "has_database_privilege" in sql:
            return [[self.create_priv]]
        if "rls_read" in sql:
            self.rls_reads += 1
            if self.rls_flip and self.rls_reads % 2 == 0:
                return [["off"]]
            return [["on"]]
        if "managed_role_on_foreign" in sql:
            return [[self.foreign_roles]]
        if "pg_auth_members" in sql and "usename" not in sql and "AS parent" not in sql:
            if self.foreign_roles:
                return self._shape([["mega_app", "foreign_login"]], ["role", "member"])
            rows = [[item.get("parent"), item.get("member")] for item in self.members]
            return self._shape(rows, ["role", "member"])
        if "pg_stat_activity" in sql and "usename" in sql and "pg_terminate_backend" not in sql:
            db = params[0] if params else self.unrelated_db
            if self.foreign_sessions:
                return self._shape([["mega_app", db]], ["usename", "datname"])
            return self._shape([], ["usename", "datname"])
        if "pg_db_role_setting" in sql:
            name = params[0] if params else ""
            return [[self.db_settings.get(name, [])]]
        if "pg_shdepend" in sql:
            name = params[0] if params else ""
            rows = [[item] for item in self.db_dependencies.get(name, [])]
            return self._shape(rows, ["role"])
        if "rolconnlimit" in sql:
            return [[dict(self.role_connlimits)]]
        if "relacl" in sql:
            name = params[0] if params else ""
            return [[self.schema_table_acl.get(name, {})]]
        if "pg_catalog.pg_database" in sql and "datacl" in sql:
            name = params[0] if params else ""
            acl = self.datacl.get(name)
            if name == self.unrelated_db and self.b_connect:
                acl = "{mega_app=c/postgres}"
            return self._shape([[name, acl]], ["db", "datacl"])
        if "datacl" in sql:
            name = params[0] if params else ""
            if name == "postgres":
                current = self.postgres_acl
                if self.postgres_acl_flip:
                    self.postgres_acl = current + ",flipped"
                return [[current]]
            return [[self.datacl.get(name)]]
        if "cl_webhook_outbox" in sql:
            return [list(self.outbox)]
        if sql.startswith("SELECT 1"):
            if self.unreachable:
                return []
            if " AS ok" in sql or self.dict_rows or self.empty_rows or self.malformed_rows:
                return self._shape([[1]], ["ok"])
            return [[1]]
        return []


def file_snapshot(root):
    root = Path(root)
    found = {}
    if not root.exists():
        return found
    for path in sorted(root.rglob("*")):
        if path.is_file():
            found[str(path.relative_to(root))] = path.read_bytes()
    return found


class _MigratorSession:
    def __init__(self, adapter, parsed):
        self._adapter = adapter
        self._parsed = parsed

    def query(self, sql, params=None):
        previous_role = getattr(self._adapter, "current_role", None)
        previous_db = getattr(self._adapter, "current_db", None)
        previous_query_db = getattr(self._adapter, "query_database", None)
        if hasattr(self._adapter, "current_role"):
            self._adapter.current_role = self._parsed["user"]
        if hasattr(self._adapter, "current_db"):
            self._adapter.current_db = self._parsed["database"]
        if hasattr(self._adapter, "query_database"):
            self._adapter.query_database = self._parsed["database"]
        try:
            return self._adapter.query(sql, params)
        finally:
            if previous_role is not None:
                self._adapter.current_role = previous_role
            if previous_db is not None:
                self._adapter.current_db = previous_db
            if hasattr(self._adapter, "query_database"):
                self._adapter.query_database = previous_query_db

