"""DL-105: 2PC drain/tail rechecks, PG physical identity and failure recovery."""
import errno
import fcntl
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import backup_restore as br
from deploy_local.py import manifest as manifest_mod

CLOSED_BARRIER = {"locked": {"mega2": True, "rustfs": True}, "open": []}
NAMESPACE_SCHEMA = "mega2"
FAMILY_SCHEMA = "mst2q_ns"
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
DRAIN_SQL = (
    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
    "WHERE datname = ANY(%s) AND pid <> pg_backend_pid() AND usename = ANY(%s)"
)
PG_REMAINING_SQL = (
    "SELECT count(*) AS remaining FROM pg_stat_activity "
    "WHERE datname = ANY(%s) AND pid <> pg_backend_pid() AND usename = ANY(%s)"
)
PG_STATS_SQL = (
    "SELECT datname, xact_commit, tup_inserted, tup_updated, tup_deleted, "
    "stats_reset::text AS stats_reset FROM pg_stat_database WHERE datname = %s"
)
REVOKE_CONNECT_SQL = (
    "SELECT d.datname AS datname, (r.rolsuper OR pg_has_role(current_user, pg_get_userbyid(d.datdba), 'MEMBER') "
    "OR pg_has_role(current_user, 'pg_database_owner', 'MEMBER')) AS ok "
    "FROM pg_database d JOIN pg_roles r ON r.rolname = current_user WHERE d.datname = ANY(%s)"
)
SHARED_ROLE_SQL = (
    "SELECT r.rolname AS role, m2.rolname AS member FROM pg_auth_members m "
    "JOIN pg_roles r ON r.oid = m.roleid JOIN pg_roles m2 ON m2.oid = m.member "
    "WHERE r.rolname = ANY(%s) AND NOT (m2.rolname = ANY(%s))"
)
ROLE_SESSION_SQL = (
    "SELECT usename, datname FROM pg_stat_activity "
    "WHERE usename = ANY(%s) AND NOT (datname = ANY(%s))"
)
CREATEROLE_SQL = "SELECT rolcreaterole AS ok FROM pg_roles WHERE rolname = current_user"
SIGNAL_BACKEND_SQL = "SELECT pg_has_role(current_user, 'pg_signal_backend', 'MEMBER') AS ok"
CONNECTIVITY_SQL = "SELECT 1 AS ok"
DUMP_SQL = (
    "-- PostgreSQL database dump\n"
    "CREATE TABLE backup_probe (id integer, note text);\n"
    "INSERT INTO backup_probe VALUES (1, 'recovered-row');\n"
    "-- PostgreSQL database dump complete\n"
)


def container_doc(name, image_id=None, running=True, policy="unless-stopped", retry=0):
    return {
        "Name": "/" + name,
        "Id": "cid-" + name,
        "Image": image_id or ("sha256:" + name),
        "Config": {"Image": "mega2:" + name},
        "State": {
            "Status": "running" if running else "exited",
            "Running": running,
            "ExitCode": 0,
            "StartedAt": "2026-12-17T00:00:00Z",
        },
        "HostConfig": {"RestartPolicy": {"Name": policy, "MaximumRetryCount": retry}},
        "RestartCount": 0,
    }


class FakeDocker:
    """Stateful enough to show what recovery actually changed."""

    def __init__(self, containers, *, recreate=True):
        self.containers = {name: json.loads(json.dumps(doc)) for name, doc in containers.items()}
        self.calls = []
        self.tags = {}
        self.recreate = recreate
        self.generation = 0

    def _find(self, ref):
        if ref in self.containers:
            return ref
        for name, doc in self.containers.items():
            if doc.get("Id") == ref:
                return name
        return None

    def _service_name(self, service):
        for name, doc in self.containers.items():
            labels = ((doc.get("Config") or {}).get("Labels") or {})
            if labels.get("com.docker.compose.service") == service or name == service:
                return name
        raise KeyError(service)

    def run(self, argv):
        argv = [str(part) for part in argv]
        self.calls.append(argv)
        if argv[0] == "inspect" and len(argv) == 2:
            name = self._find(argv[1])
            if name is not None:
                return 0, json.dumps([self.containers[name]]), ""
            return 1, "", "no such container"
        if argv[0] == "image" and argv[1] == "inspect":
            return 0, "[]", ""
        if argv[0] == "update":
            name = self._find(argv[-1])
            policy = argv[1].split("=", 1)[1]
            self.containers[name]["HostConfig"]["RestartPolicy"]["Name"] = policy
            return 0, "", ""
        if argv[0] == "compose" and "ps" in argv:
            service = argv[-1]
            name = self._find(service) or self._service_name(service)
            return 0, self.containers[name]["Id"] + "\n", ""
        if argv[0] == "compose":
            if self.recreate:
                service = argv[-1]
                name = self._find(service) or self._service_name(service)
                self.generation += 1
                doc = self.containers[name]
                doc["Id"] = "recreated-%s-%d" % (name, self.generation)
                doc["State"]["Running"] = True
                doc["State"]["Status"] = "running"
            return 0, "", ""
        if argv[0] == "tag":
            self.tags[argv[2]] = argv[1]
            return 0, "", ""
        return 0, "", ""


class RunOnlyDocker:
    """The published driver protocol exposes only `run`."""

    def __init__(self, inner):
        self.inner = inner

    def run(self, argv):
        return self.inner.run(argv)


class FakePg:
    """Answers the literal catalog SQL the collector and the drain issue."""

    def __init__(self, database, *, oid=101, bound=True, pending=0, stats=None, cluster="7000000000000000001"):
        self.database = database
        self.oid = oid
        self.bound = bound
        self.pending = pending
        self.cluster = cluster
        self.queries = []
        self.executed = []
        self.preimage = {"mega2": None, "project": None}
        self.stats = stats if stats is not None else {
            "xact_commit": 10, "tup_inserted": 0, "tup_updated": 0, "tup_deleted": 0,
            "stats_reset": "2026-12-16 00:00:00+00",
        }
        self.namespace_oid = oid
        self.namespace_name = database
        self.remaining = 0
        self.terminate = True

    def query(self, sql, params=()):
        self.queries.append((sql, tuple(params)))
        self.assert_allowed(sql)
        if sql == PG_CONTROL_SQL:
            return [{"system_identifier": self.cluster}]
        if sql == PG_CURRENT_DATABASE_SQL:
            return [{"datname": self.database}]
        if sql == PREPARED_XACTS_SQL:
            pending = self.pending
            if callable(getattr(self, "pending_for", None)):
                pending = self.pending_for(params)
            return [{"pending": pending}]
        if sql == PG_REMAINING_SQL:
            return [{"remaining": self.remaining}]
        if sql == PG_RELATION_SCHEMA_SQL:
            if not self.bound:
                return []
            if params == ("mst2_metadata_namespace",):
                return [{"schema_name": NAMESPACE_SCHEMA}]
            if params == ("mst2_metadata_family_identity",):
                return [{"schema_name": FAMILY_SCHEMA}]
            return []
        if sql == PG_NAMESPACE_SQL % ('"%s"' % NAMESPACE_SCHEMA):
            if not self.bound and not getattr(self, "generic_only", False):
                return []
            if getattr(self, "generic_only", False):
                return [{
                    "database_name": self.namespace_name,
                    "database_oid": self.namespace_oid,
                    "core_schema_oid": 2200,
                    "storage_uuid": "store-" + self.database,
                    "metadata_schema": FAMILY_SCHEMA,
                    "graph_domain": "generic-v1",
                    "namespace_uuid": "ns-" + self.database,
                }]
            return [{
                "database_name": self.namespace_name,
                "database_oid": self.namespace_oid,
                "core_schema_oid": getattr(self, "namespace_schema_oid", 2200),
                "storage_uuid": getattr(self, "namespace_storage", "store-" + self.database),
                "metadata_schema": FAMILY_SCHEMA,
                "graph_domain": "qualified-v1",
                "namespace_uuid": "ns-" + self.database,
            }]
        if sql == PG_FAMILY_SQL % ('"%s"' % FAMILY_SCHEMA):
            if not self.bound:
                return []
            return [{
                "namespace_uuid": "ns-" + self.database,
                "storage_uuid": getattr(self, "family_storage", "store-" + self.database),
                "core_schema_oid": getattr(self, "family_schema_oid", 2200),
                "metadata_schema_oid": 2300,
            }]
        if sql == DRAIN_SQL:
            return [{"pg_terminate_backend": self.terminate}]
        if sql == PG_STATS_SQL:
            return [{"datname": params[0], **self.stats}]
        if sql == PG_DATABASE_OID_SQL:
            return [{"oid": self.oid}]
        if sql == "SELECT datname, datacl FROM pg_database WHERE datname = %s":
            return [{"datname": params[0], "datacl": self.preimage.get(params[0])}]
        if sql == CONNECTIVITY_SQL:
            return [{"ok": 1}]
        if sql == CREATEROLE_SQL or sql == SIGNAL_BACKEND_SQL:
            return [{"ok": True}]
        if sql == REVOKE_CONNECT_SQL:
            return [{"datname": name, "ok": True} for name in params[0]]
        if sql == SHARED_ROLE_SQL or sql == ROLE_SESSION_SQL:
            return []
        if sql == br.EXPORTER_CAPABILITY_SQL:
            return [{
                "datname": self.database,
                "tables": 3,
                "sequences": 1,
                "rls_tables": 0,
                "acl_tables": 1,
            }]
        return []

    def assert_allowed(self, sql):
        if "pg_trigger" in sql or "storage_route_metadata_family" in sql:
            raise AssertionError("identity probe used the wrong catalog: %s" % sql)
        if "FROM mst2_metadata_family_identity" in sql and '"%s"' % FAMILY_SCHEMA not in sql:
            raise AssertionError("family table was read without its schema: %s" % sql)

    def execute(self, sql, params=()):
        self.executed.append(sql)
        return 1


def connect_map(*handles):
    table = {handle.database: handle for handle in handles}

    def connect(name):
        return table[name]

    return connect


class PgIdentityTests(unittest.TestCase):
    def test_dl105_identity_reads_real_tables_per_database(self):
        mega2 = FakePg("mega2", oid=101, bound=True)
        project = FakePg("project", oid=202, bound=False)
        seen = []

        def connect(name):
            seen.append(name)
            return {"mega2": mega2, "project": project}[name]

        document = br.collect_pg_physical_identity(mega2, ["mega2", "project"], connect=connect)
        self.assertEqual(seen, ["mega2", "project"])
        self.assertEqual(document["schema"], "mega2.pg-physical-identity.v1")
        self.assertEqual(document["system_identifier"], "7000000000000000001")
        self.assertTrue(document["has_mst2_physical_identity_binding"])
        self.assertTrue(document["databases"]["mega2"]["has_mst2_physical_identity_binding"])
        self.assertFalse(document["databases"]["project"]["has_mst2_physical_identity_binding"])
        self.assertEqual(document["databases"]["mega2"]["oid"], 101)
        self.assertEqual(document["databases"]["project"]["oid"], 202)
        self.assertEqual(document["databases"]["mega2"]["namespace_database_oid"], 101)
        self.assertNotEqual(
            document["databases"]["mega2"]["source_fingerprint"],
            document["databases"]["project"]["source_fingerprint"],
        )
        namespace_sql = br.PG_NAMESPACE_SQL % '"mega2"'
        family_sql = br.PG_FAMILY_SQL % '"mst2q_ns"'
        self.assertIn(namespace_sql, [sql for sql, _ in mega2.queries])
        self.assertIn(family_sql, [sql for sql, _ in mega2.queries])
        self.assertEqual(br.PG_CONTROL_SQL, PG_CONTROL_SQL)
        self.assertEqual(br.PG_CURRENT_DATABASE_SQL, PG_CURRENT_DATABASE_SQL)
        self.assertEqual(br.PG_DATABASE_OID_SQL, PG_DATABASE_OID_SQL)
        self.assertEqual(br.PG_RELATION_SCHEMA_SQL, PG_RELATION_SCHEMA_SQL)
        self.assertEqual(br.PG_NAMESPACE_SQL, PG_NAMESPACE_SQL)
        self.assertEqual(br.PG_FAMILY_SQL, PG_FAMILY_SQL)
        self.assertEqual(br.PREPARED_XACTS_SQL, PREPARED_XACTS_SQL)
        self.assertEqual(br.DRAIN_SQL, DRAIN_SQL)
        self.assertEqual(br.PG_REMAINING_SQL, PG_REMAINING_SQL)

    def test_dl105_identity_requires_a_handle_and_the_live_binding(self):
        pg = FakePg("mega2")
        with self.assertRaises(br.BackupError) as caught:
            br.collect_pg_physical_identity(pg, ["mega2"])
        self.assertEqual(caught.exception.code, "PG_IDENTITY_CONNECT_REQUIRED")
        wrong = FakePg("mega2", oid=101, bound=True)
        wrong.database = "other"
        with self.assertRaises(br.BackupError) as caught:
            br.collect_pg_physical_identity(pg, ["mega2"], connect=lambda name: wrong)
        self.assertEqual(caught.exception.code, "PG_IDENTITY_DATABASE_MISMATCH")
        mismatched = FakePg("mega2", oid=101, bound=True)
        mismatched.namespace_oid = 999
        mismatched.namespace_name = "other"
        document = br.collect_pg_physical_identity(mismatched, ["mega2"], connect=lambda name: mismatched)
        self.assertFalse(document["databases"]["mega2"]["has_mst2_physical_identity_binding"])
        self.assertEqual(document["databases"]["mega2"]["namespace_database_oid"], 999)
        empty = FakePg("mega2")
        empty.query = lambda sql, params=(): [] if sql == br.PG_CONTROL_SQL else FakePg.query(empty, sql, params)
        with self.assertRaises(br.BackupError) as caught:
            br.collect_pg_physical_identity(empty, ["mega2"], connect=lambda name: empty)
        self.assertEqual(caught.exception.code, "PG_IDENTITY_CLUSTER_MISSING")

    def test_dl105_identity_file_is_private_and_validated(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o700)
            pg = FakePg("mega2")
            document = br.collect_pg_physical_identity(pg, ["mega2"], connect=lambda name: pg)
            path = Path(tmp) / br.PG_IDENTITY_FILE
            br.write_pg_physical_identity(path, document)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            self.assertEqual(br.read_pg_physical_identity(path)["databases"]["mega2"]["oid"], 101)
            broken = json.loads(path.read_text(encoding="utf-8"))
            broken["databases"]["mega2"].pop("source_fingerprint")
            with self.assertRaises(br.BackupError) as caught:
                br.validate_pg_identity(broken)
            self.assertEqual(caught.exception.code, "PG_IDENTITY_FIELD_MISSING")
            broken2 = json.loads(path.read_text(encoding="utf-8"))
            broken2["has_mst2_physical_identity_binding"] = False
            with self.assertRaises(br.BackupError):
                br.validate_pg_identity(broken2)
            broken3 = json.loads(path.read_text(encoding="utf-8"))
            broken3.pop("system_identifier")
            with self.assertRaises(br.BackupError) as caught:
                br.validate_pg_identity(broken3)
            self.assertEqual(caught.exception.code, "PG_IDENTITY_CLUSTER_MISSING")
            with self.assertRaises(br.BackupError) as caught:
                br.validate_pg_identity({"schema": "other", "databases": {}})
            self.assertEqual(caught.exception.code, "PG_IDENTITY_SCHEMA")
            with self.assertRaises(br.BackupError) as caught:
                br.validate_pg_identity({"schema": br.PG_IDENTITY_SCHEMA, "captured_at": "x", "databases": {}})
            self.assertEqual(caught.exception.code, "PG_IDENTITY_EMPTY")


class PreparedXactTests(unittest.TestCase):
    def test_dl105_missing_or_malformed_count_is_not_zero(self):
        for rows in ([], [{}], [{"pending": None}], [{"pending": 0}, {"pending": 1}],
                     [{"pending": "0"}], [{"pending": True}], [{"pending": -1}]):
            pg = FakePg("mega2")
            pg.query = lambda sql, params=(), rows=rows: rows
            with self.assertRaises(br.BackupError) as caught:
                br.assert_no_prepared_xacts(pg, ["mega2"], phase="drain")
            self.assertEqual(caught.exception.code, "EXTERNAL_PG_PREPARED_XACTS_UNKNOWN", rows)

    def test_dl105_positive_count_refuses_with_the_phase(self):
        pg = FakePg("mega2", pending=2)
        with self.assertRaises(br.BackupError) as caught:
            br.assert_no_prepared_xacts(pg, ["mega2", "project"], phase="tail")
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_PREPARED_XACTS_PRESENT")
        self.assertIn("tail", str(caught.exception))
        self.assertEqual(pg.queries[-1], (PREPARED_XACTS_SQL, (["mega2", "project"],)))
        self.assertEqual(br.assert_no_prepared_xacts(FakePg("mega2"), ["mega2"], phase="drain"), 0)


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.chmod(self.tmp.name, 0o700)
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        containers = [
            container_doc("mega2", policy="on-failure", retry=3),
            container_doc("rustfs", running=False, policy="unless-stopped"),
        ]
        self.fence = br.fence_state_document(
            "tx-rec", containers, {"apply_order": ["mega2", "project"], "preimage": {"mega2": None}}
        )
        self.docker = FakeDocker({doc["Name"].lstrip("/"): doc for doc in containers})

    def test_dl105_fence_records_the_bounded_retry_without_injection(self):
        self.assertEqual(self.fence["restart_limits"], {"mega2": 3})
        self.assertEqual(br.restart_policy_value(self.fence, "mega2"), "on-failure:3")
        self.assertNotIn("restart_limits", self.fence["services"]["mega2"])

    def test_dl105_empty_compose_is_refused_before_any_docker_call(self):
        path = br.rollback_compose_path(self.root, "tx-rec")
        path.write_text("services:\n", encoding="utf-8")
        with self.assertRaises(br.BackupError) as caught:
            br.recover_backup_failure(self.docker, self.root, self.fence, "tx-rec")
        self.assertEqual(caught.exception.code, "ROLLBACK_COMPOSE_DRIFT")
        self.assertEqual(self.docker.calls, [])

    def test_dl105_late_pin_drift_makes_zero_docker_calls(self):
        br.write_rollback_compose(self.root, self.fence, "tx-rec")
        path = br.rollback_compose_path(self.root, "tx-rec")
        text = path.read_text(encoding="utf-8").replace("sha256:rustfs", "sha256:other")
        path.write_text(text, encoding="utf-8")
        with self.assertRaises(br.BackupError) as caught:
            br.recover_backup_failure(self.docker, self.root, self.fence, "tx-rec")
        self.assertEqual(caught.exception.code, "ROLLBACK_COMPOSE_DRIFT")
        self.assertEqual(self.docker.calls, [])

    def test_dl105_recovery_restores_policy_and_retry_count_without_latest(self):
        br.write_rollback_compose(self.root, self.fence, "tx-rec")
        result = br.recover_backup_failure(RunOnlyDocker(self.docker), self.root, self.fence, "tx-rec")
        compose = [call for call in self.docker.calls if call[0] == "compose" and "up" in call]
        self.assertEqual(
            compose,
            [
                ["compose", "-f", str(br.rollback_compose_path(self.root, "tx-rec")), "-p", "mega2",
                 "up", "-d", "--force-recreate", "--pull", "never", "mega2"],
                ["compose", "-f", str(br.rollback_compose_path(self.root, "tx-rec")), "-p", "mega2",
                 "up", "-d", "--force-recreate", "--pull", "never", "rustfs"],
            ],
        )
        updates = [call for call in self.docker.calls if call[0] == "update"]
        self.assertEqual(len(updates), 2)
        self.assertEqual(updates[0][1], "--restart=on-failure:3")
        self.assertEqual(updates[1][1], "--restart=unless-stopped")
        self.assertEqual(result["restart_policies"]["mega2"], "on-failure:3")
        self.assertNotEqual(result["resolved"]["mega2"], "cid-mega2")
        self.assertEqual(self.docker.containers["mega2"]["HostConfig"]["RestartPolicy"]["Name"], "on-failure:3")
        self.assertEqual(self.docker.containers["rustfs"]["HostConfig"]["RestartPolicy"]["Name"], "unless-stopped")
        self.assertTrue(self.docker.containers["mega2"]["State"]["Running"])
        self.assertFalse(result["shared_latest_touched"])
        self.assertTrue(all("--pull" in call and call[call.index("--pull") + 1] == "never" for call in compose))
        self.assertFalse(any(call[0] in ("tag", "pull") for call in self.docker.calls))
        self.assertEqual(self.docker.tags, {})

    def test_dl105_noop_compose_is_not_reported_as_rebuilt(self):
        containers = [
            container_doc("mega2", policy="on-failure", retry=3),
            container_doc("rustfs", running=False, policy="unless-stopped"),
        ]
        for doc in containers:
            doc["State"]["Running"] = False
            doc["State"]["Status"] = "exited"
        docker = FakeDocker({doc["Name"].lstrip("/"): doc for doc in containers}, recreate=False)
        fence = br.fence_state_document("tx-rec", containers, {"apply_order": ["mega2"]})
        br.write_rollback_compose(self.root, fence, "tx-rec")
        with self.assertRaises(br.BackupError) as caught:
            br.recover_backup_failure(docker, self.root, fence, "tx-rec")
        self.assertEqual(caught.exception.code, "ROLLBACK_NOT_RECREATED")
        self.assertEqual(docker.containers["mega2"]["Id"], "cid-mega2")

    def test_dl105_latest_pin_and_failed_update_are_refused(self):
        br.write_rollback_compose(self.root, self.fence, "tx-rec")
        path = br.rollback_compose_path(self.root, "tx-rec")
        path.write_text(path.read_text(encoding="utf-8").replace("sha256:mega2", "mega2:latest"), encoding="utf-8")
        with self.assertRaises(br.BackupError) as caught:
            br.recover_backup_failure(self.docker, self.root, self.fence, "tx-rec")
        self.assertEqual(caught.exception.code, "ROLLBACK_COMPOSE_DRIFT")
        self.assertEqual(self.docker.calls, [])
        path.unlink()
        br.write_rollback_compose(self.root, self.fence, "tx-rec")
        original = self.docker.run

        def fail_update(argv):
            if argv and argv[0] == "update":
                self.docker.calls.append([str(part) for part in argv])
                return 1, "", "update failed"
            return original(argv)

        self.docker.run = fail_update
        with self.assertRaises(br.BackupError) as caught:
            br.recover_backup_failure(self.docker, self.root, self.fence, "tx-rec")
        self.assertEqual(caught.exception.code, "ROLLBACK_RESTART_POLICY_FAILED")
        updates = [call for call in self.docker.calls if call and call[0] == "update"]
        self.assertEqual(len(updates), 2)


class GuardedExportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.chmod(self.tmp.name, 0o700)
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.bind = self.root / "bind"
        (self.bind / "data").mkdir(parents=True)
        (self.bind / "data" / "a.txt").write_text("alpha", encoding="utf-8")
        self.mega2_root = self.root / "runtime"
        self.mega2_root.mkdir()
        (self.mega2_root / "config.toml").write_text("version = 1", encoding="utf-8")
        self.pg = FakePg("mega2", oid=101, bound=True)
        self.project = FakePg("project", oid=202, bound=False)
        containers = [
            container_doc("mega2", running=False, policy="no"),
            container_doc("rustfs", running=False, policy="no"),
        ]
        self.docker = FakeDocker({doc["Name"].lstrip("/"): doc for doc in containers})
        state = br.lock_external_pg(self.pg, ["mega2", "project"], ["mega2_app"], ["mega2", "project"])
        self.fence = br.fence_state_document("tx-seq", containers, state)
        self.pg.executed.clear()
        self.recovered = []

    def run_export(self, export_phase, recovery=None, barrier=CLOSED_BARRIER, connect=None):
        if recovery is None:
            recovery = lambda: self.recovered.append("services")
        if connect is None:
            connect = connect_map(self.pg, self.project)
        return br.run_guarded_export(
            self.docker,
            self.fence,
            pg=self.pg,
            managed_dbs=["mega2", "project"],
            managed_roles=["mega2_app"],
            bind_root=self.bind,
            mega2_root=self.mega2_root,
            identity_path=self.root / br.PG_IDENTITY_FILE,
            export_phase=export_phase,
            barrier=barrier,
            connect=connect,
            recovery=recovery,
        )

    def phases(self):
        order = []
        for sql, _params in self.pg.queries:
            if sql == DRAIN_SQL:
                order.append("drain")
            elif sql == PREPARED_XACTS_SQL:
                order.append("2pc")
            elif "mst2_metadata_namespace" in sql and sql.startswith("SELECT database_name"):
                order.append("identity")
        return order

    def test_dl105_sequence_orders_drain_identity_and_two_2pc_checks(self):
        events = []

        def export():
            events.append("export")
            return {"written": 1}

        result = self.run_export(export)
        order = self.phases()
        self.assertEqual(order[0], "drain")
        self.assertEqual(order[1], "2pc")
        self.assertIn("identity", order)
        self.assertEqual(order[-1], "2pc")
        self.assertEqual(order.count("2pc"), 2)
        self.assertEqual(events, ["export"])
        self.assertTrue((self.root / br.PG_IDENTITY_FILE).is_file())
        self.assertEqual(result["identity"]["databases"]["mega2"]["oid"], 101)
        self.assertEqual(result["identity"]["databases"]["project"]["oid"], 202)
        self.assertFalse(result["identity"]["databases"]["project"]["has_mst2_physical_identity_binding"])
        self.assertTrue(result["tail"]["ok"])
        prepared = [params for sql, params in self.pg.queries if sql == br.PREPARED_XACTS_SQL]
        self.assertEqual(prepared, [(["mega2", "project"],), (["mega2", "project"],)])

    def test_dl105_late_prepared_xact_restores_pg_and_recovers_services(self):
        recovered = []

        def export():
            self.pg.pending = 1
            return None

        with self.assertRaises(br.BackupError) as caught:
            self.run_export(export, recovery=lambda: recovered.append("services"))
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_PREPARED_XACTS_PRESENT")
        self.assertIn("phase=tail", str(caught.exception))
        self.assertEqual(recovered, ["services"])
        self.assertTrue(caught.exception.recovery["pg_restored"])
        self.assertTrue(caught.exception.recovery["services_recovered"])
        self.assertEqual(
            self.pg.executed,
            ['GRANT CONNECT ON DATABASE "project" TO PUBLIC', 'GRANT CONNECT ON DATABASE "mega2" TO PUBLIC'],
        )

    def test_dl105_drain_prepared_xact_restores_pg_and_recovers_services(self):
        self.pg.pending = 1
        recovered = []
        with self.assertRaises(br.BackupError) as caught:
            self.run_export(lambda: None, recovery=lambda: recovered.append("services"))
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_PREPARED_XACTS_PRESENT")
        self.assertIn("phase=drain", str(caught.exception))
        self.assertEqual(recovered, ["services"])
        self.assertEqual(
            self.pg.executed,
            ['GRANT CONNECT ON DATABASE "project" TO PUBLIC', 'GRANT CONNECT ON DATABASE "mega2" TO PUBLIC'],
        )
        self.assertFalse((self.root / br.PG_IDENTITY_FILE).exists())

    def test_dl105_open_barrier_and_failed_drain_recover(self):
        recovered = []
        with self.assertRaises(br.BackupError) as caught:
            self.run_export(lambda: None, recovery=lambda: recovered.append("services"), barrier=None)
        self.assertEqual(caught.exception.code, "BACKUP_BARRIER_OPEN")
        self.assertEqual(recovered, ["services"])
        recovered.clear()
        self.pg.executed.clear()
        self.pg.terminate = False
        with self.assertRaises(br.BackupError) as caught:
            self.run_export(
                lambda: None,
                recovery=lambda: recovered.append("services"),
                barrier={"locked": {"mega2": True}, "open": []},
            )
        self.assertEqual(caught.exception.code, "BACKUP_BARRIER_OPEN")
        recovered.clear()
        self.pg.terminate = False
        with self.assertRaises(br.BackupError) as caught:
            self.run_export(lambda: None, recovery=lambda: recovered.append("services"))
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_DRAIN_INCOMPLETE")
        self.assertEqual(recovered, ["services"])

    def test_dl105_export_runtime_error_and_identity_write_recover(self):
        recovered = []

        def boom():
            raise RuntimeError("export failed")

        with self.assertRaises(RuntimeError):
            self.run_export(boom, recovery=lambda: recovered.append("services"))
        self.assertEqual(recovered, ["services"])
        self.assertIn('GRANT CONNECT ON DATABASE "mega2" TO PUBLIC', self.pg.executed)
        recovered.clear()
        self.pg.executed.clear()
        blocker = self.root / "not-a-dir"
        blocker.write_text("x", encoding="utf-8")
        identity = blocker / br.PG_IDENTITY_FILE
        with self.assertRaises(OSError):
            br.run_guarded_export(
                self.docker,
                self.fence,
                pg=self.pg,
                managed_dbs=["mega2", "project"],
                managed_roles=["mega2_app"],
                bind_root=self.bind,
                mega2_root=self.mega2_root,
                identity_path=identity,
                export_phase=lambda: None,
                barrier=CLOSED_BARRIER,
                connect=connect_map(self.pg, self.project),
                recovery=lambda: recovered.append("services"),
            )
        self.assertEqual(recovered, ["services"])

    def test_dl105_pg_restore_failure_does_not_skip_service_recovery(self):
        recovered = []
        original = self.pg.execute

        def failing(sql, params=()):
            if sql.startswith("GRANT"):
                raise RuntimeError("acl restore failed")
            return original(sql, params)

        self.pg.execute = failing
        with self.assertRaises(br.BackupError):
            self.run_export(lambda: self.pg.__setattr__("pending", 1), recovery=lambda: recovered.append("services"))
        self.assertEqual(recovered, ["services"])

    def test_dl105_rollback_compose_keeps_the_recorded_container_shape(self):
        containers = [
            container_doc("mega2", policy="on-failure", retry=3),
            container_doc("rustfs", running=False, policy="unless-stopped"),
        ]
        containers[0]["HostConfig"]["NetworkMode"] = "mega2_default"
        containers[0]["HostConfig"]["Binds"] = ["/srv/mega2:/var/lib/mega2"]
        containers[0]["Config"]["Env"] = ["MEGA_MODE=prod"]
        containers[0]["HostConfig"]["PortBindings"] = {
            "8080/tcp": [{"HostIp": "127.0.0.1", "HostPort": "8080"}],
        }
        fence = br.fence_state_document("tx-shape", containers, {})
        text = br.render_rollback_compose("tx-shape", fence)
        self.assertIn('container_name: "mega2"', text)
        self.assertIn('network_mode: "mega2_default"', text)
        self.assertIn("/srv/mega2:/var/lib/mega2", text)
        self.assertIn("MEGA_MODE", text)
        self.assertIn("127.0.0.1:8080:8080/tcp", text)
        self.assertEqual(br.parse_rollback_compose(text), {"mega2": "sha256:mega2", "rustfs": "sha256:rustfs"})
        self.assertEqual(sorted(fence["services"]["mega2"]), sorted(br.SERVICE_SNAPSHOT_FIELDS))


class Dl105HardeningTests(unittest.TestCase):
    def test_dl105_named_volume_is_declared_external(self):
        doc = container_doc("mega2-postgres-1", running=False, policy="no")
        doc["Config"]["Labels"] = {
            "com.docker.compose.project": "mega2",
            "com.docker.compose.service": "postgres",
        }
        doc["HostConfig"]["Binds"] = ["proj_mega2-data:/var/lib/mega2:rw"]
        fence = br.fence_state_document("tx-vol", [doc], {})
        text = br.render_rollback_compose("tx-vol", fence)
        self.assertIn("  postgres:", text)
        self.assertIn('container_name: "mega2-postgres-1"', text)
        self.assertIn("volumes:", text)
        self.assertIn("  proj_mega2-data:", text)
        self.assertIn("    external: true", text)
        self.assertEqual(br.parse_rollback_compose(text), {"postgres": "sha256:mega2-postgres-1"})

    def test_dl105_runtime_shape_keeps_command_aliases_and_readonly_mounts(self):
        doc = container_doc("mega2-mega2-1", running=False, policy="no")
        doc["Config"]["Labels"] = {
            "com.docker.compose.project": "mega2",
            "com.docker.compose.service": "mega2",
        }
        doc["Config"]["Cmd"] = ["service", "http", "--host", "127.0.0.1", "-p", "9000"]
        doc["Config"]["Entrypoint"] = ["/entrypoint.sh"]
        doc["Config"]["User"] = "mega2"
        doc["Config"]["WorkingDir"] = "/app"
        doc["Config"]["Env"] = ["LABEL=$REGION", "CHANNEL=demo:latest"]
        doc["HostConfig"]["NetworkMode"] = "mega2_default"
        doc["HostConfig"]["Binds"] = ["/srv/ca.pem:/etc/mega2/ca.pem:ro"]
        doc["Mounts"] = [
            {"Type": "bind", "Source": "/srv/ca.pem", "Destination": "/etc/mega2/ca.pem", "RW": False},
            {"Type": "volume", "Name": "mega2-data", "Source": "/var/lib/docker/volumes/mega2-data/_data",
             "Destination": "/var/lib/mega2", "RW": True},
        ]
        doc["NetworkSettings"] = {"Networks": {"mega2_default": {"Aliases": ["mega2-mega2-1", "mega2"]}}}
        fence = br.fence_state_document("tx-shape2", [doc], {})
        text = br.render_rollback_compose("tx-shape2", fence)
        self.assertIn("  mega2:", text)
        self.assertNotIn("  mega2-mega2-1:", text)
        self.assertIn('- "service"', text)
        self.assertIn('- "http"', text)
        self.assertIn('- "/entrypoint.sh"', text)
        self.assertIn('user: "mega2"', text)
        self.assertIn('working_dir: "/app"', text)
        self.assertIn("/srv/ca.pem:/etc/mega2/ca.pem:ro", text)
        self.assertIn("mega2-data:/var/lib/mega2", text)
        self.assertNotIn("/var/lib/docker/volumes/mega2-data/_data", text)
        self.assertIn("aliases:", text)
        self.assertIn('- "mega2"', text)
        self.assertIn('"LABEL": "$$REGION"', text)
        self.assertIn('"CHANNEL": "demo:latest"', text)
        self.assertFalse(br.rollback_image_is_latest("sha256:mega2-mega2-1"))

    def test_dl105_latest_image_field_is_refused_without_scanning_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o700)
            doc = container_doc("mega2", image_id="mega2:latest", running=False, policy="no")
            doc["Config"]["Env"] = ["RUNNER_IMAGE=foo/bar:latest"]
            fence = br.fence_state_document("tx-latest", [doc], {})
            root = Path(tmp)
            br.write_rollback_compose(root, fence, "tx-latest")
            docker = FakeDocker({"mega2": doc})
            with self.assertRaises(br.BackupError) as caught:
                br.recover_backup_failure(docker, root, fence, "tx-latest")
            self.assertEqual(caught.exception.code, "SHARED_LATEST_MUTATION")
            self.assertEqual(docker.calls, [])

    def test_dl105_running_or_replaced_container_is_refused(self):
        running = container_doc("mega2", running=True, policy="unless-stopped")
        rustfs = container_doc("rustfs", running=False, policy="no")
        fence = br.fence_state_document("tx-live", [running, rustfs], {
            "apply_order": ["mega2"], "preimage": {"mega2": {"public_connect": True}}, "roles": ["mega2_app"],
        })
        docker = FakeDocker({"mega2": running, "rustfs": rustfs})
        with self.assertRaises(br.BackupError) as caught:
            br.recheck_fenced_barrier(docker, fence)
        self.assertEqual(caught.exception.code, "BACKUP_BARRIER_OPEN")
        stopped = container_doc("mega2", running=False, policy="no")
        fence = br.fence_state_document("tx-live", [stopped, rustfs], {
            "apply_order": ["mega2"], "preimage": {"mega2": {"public_connect": True}}, "roles": ["mega2_app"],
        })
        replaced = json.loads(json.dumps(stopped))
        replaced["Id"] = "cid-replaced"
        docker = FakeDocker({"mega2": replaced, "rustfs": rustfs})
        with self.assertRaises(br.BackupError) as caught:
            br.recheck_fenced_barrier(docker, fence)
        self.assertEqual(caught.exception.code, "BACKUP_BARRIER_OPEN")

    def test_dl105_scope_omission_and_empty_roles_are_refused(self):
        pg = FakePg("mega2")
        state = br.lock_external_pg(pg, ["mega2", "project"], ["mega2_app"], ["mega2", "project"])
        containers = [
            container_doc("mega2", running=False, policy="no"),
            container_doc("rustfs", running=False, policy="no"),
        ]
        fence = br.fence_state_document("tx-scope", containers, state)
        with self.assertRaises(br.BackupError) as caught:
            br.freeze_backup_scope(["mega2"], ["mega2_app"], fence)
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_LOCK_STATE_INCOMPLETE")
        with self.assertRaises(br.BackupError) as caught:
            br.freeze_backup_scope(["mega2", "project"], [], fence)
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_ROLE_SCOPE_EMPTY")

    def test_dl105_missing_recovery_restores_the_preimage(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o700)
            root = Path(tmp)
            bind = root / "bind"
            bind.mkdir()
            runtime = root / "runtime"
            runtime.mkdir()
            pg = FakePg("mega2")
            project = FakePg("project", oid=202, bound=False)
            state = br.lock_external_pg(pg, ["mega2", "project"], ["mega2_app"], ["mega2", "project"])
            pg.executed.clear()
            containers = [
                container_doc("mega2", running=False, policy="no"),
                container_doc("rustfs", running=False, policy="no"),
            ]
            fence = br.fence_state_document("tx-recov", containers, state)
            docker = FakeDocker({doc["Name"].lstrip("/"): doc for doc in containers})
            with self.assertRaises(br.BackupError) as caught:
                br.run_guarded_export(
                    docker, fence, pg=pg, managed_dbs=["mega2", "project"], managed_roles=["mega2_app"],
                    bind_root=bind, mega2_root=runtime, identity_path=root / br.PG_IDENTITY_FILE,
                    export_phase=lambda: None, barrier=CLOSED_BARRIER,
                    connect=connect_map(pg, project), recovery=None,
                )
            self.assertEqual(caught.exception.code, "BACKUP_RECOVERY_REQUIRED")
            self.assertTrue(caught.exception.recovery["pg_restored"])
            self.assertEqual(
                pg.executed,
                ['GRANT CONNECT ON DATABASE "project" TO PUBLIC', 'GRANT CONNECT ON DATABASE "mega2" TO PUBLIC'],
            )

    def test_dl105_empty_preimage_is_not_reported_restored(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o700)
            root = Path(tmp)
            bind = root / "bind"
            bind.mkdir()
            runtime = root / "runtime"
            runtime.mkdir()
            pg = FakePg("mega2", pending=1)
            project = FakePg("project", oid=202, bound=False)
            containers = [
                container_doc("mega2", running=False, policy="no"),
                container_doc("rustfs", running=False, policy="no"),
            ]
            fence = br.fence_state_document("tx-empty", containers, {"external": True})
            fence["external_pg_lock_state"] = {}
            docker = FakeDocker({doc["Name"].lstrip("/"): doc for doc in containers})
            with self.assertRaises(br.BackupError) as caught:
                br.run_guarded_export(
                    docker, fence, pg=pg, managed_dbs=["mega2", "project"], managed_roles=["mega2_app"],
                    bind_root=bind, mega2_root=runtime, identity_path=root / br.PG_IDENTITY_FILE,
                    export_phase=lambda: None, barrier=CLOSED_BARRIER,
                    connect=connect_map(pg, project), recovery=lambda: None,
                )
            self.assertEqual(caught.exception.code, "EXTERNAL_PG_LOCK_STATE_MISSING")
            self.assertFalse(getattr(caught.exception, "recovery", {}).get("pg_restored"))

    def test_dl105_partial_rebuild_still_restores_healthy_peer_policy(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o700)
            root = Path(tmp)
            containers = [
                container_doc("mega2", policy="on-failure", retry=3),
                container_doc("rustfs", running=False, policy="unless-stopped"),
            ]
            fence = br.fence_state_document("tx-partial", containers, {})
            docker = FakeDocker({doc["Name"].lstrip("/"): doc for doc in containers})
            br.write_rollback_compose(root, fence, "tx-partial")
            original = docker.run

            def fail_rustfs(argv):
                if argv and argv[0] == "compose" and "up" in argv and argv[-1] == "rustfs":
                    docker.calls.append([str(part) for part in argv])
                    return 1, "", "up failed"
                return original(argv)

            docker.run = fail_rustfs
            with self.assertRaises(br.BackupError) as caught:
                br.recover_backup_failure(docker, root, fence, "tx-partial")
            self.assertEqual(caught.exception.code, "ROLLBACK_REBUILD_FAILED")
            updates = [call for call in docker.calls if call and call[0] == "update"]
            self.assertTrue(any(call[1] == "--restart=on-failure:3" for call in updates))

    def test_dl105_contradictory_identity_and_text_oid_are_handled(self):
        pg = FakePg("mega2", oid="101", bound=True)
        pg.namespace_oid = "101"
        document = br.collect_pg_physical_identity(pg, ["mega2"], connect=lambda name: pg)
        self.assertTrue(document["databases"]["mega2"]["has_mst2_physical_identity_binding"])
        self.assertEqual(document["databases"]["mega2"]["oid"], 101)
        bad = FakePg("mega2", bound=True)
        bad.family_storage = "other"
        bad.family_schema_oid = 999
        with self.assertRaises(br.BackupError) as caught:
            br.collect_pg_physical_identity(bad, ["mega2"], connect=lambda name: bad)
        self.assertEqual(caught.exception.code, "PG_IDENTITY_BINDING_MISMATCH")
        document = br.collect_pg_physical_identity(FakePg("mega2"), ["mega2"], connect=lambda name: FakePg("mega2"))
        document["databases"]["mega2"]["mst2_metadata_namespace"] = False
        document["databases"]["mega2"]["mst2_metadata_family_identity"] = False
        with self.assertRaises(br.BackupError) as caught:
            br.validate_pg_identity(document)
        self.assertEqual(caught.exception.code, "PG_IDENTITY_BINDING_MISMATCH")
        generic = FakePg("mega2", bound=True)
        generic.generic_only = True
        recorded = br.collect_pg_physical_identity(generic, ["mega2"], connect=lambda name: generic)
        self.assertTrue(recorded["databases"]["mega2"]["mst2_metadata_namespace"])
        self.assertFalse(recorded["databases"]["mega2"]["has_mst2_physical_identity_binding"])

    def test_dl105_guarded_export_recovers_with_the_real_rebuild(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o700)
            root = Path(tmp)
            bind = root / "bind"
            (bind / "data").mkdir(parents=True)
            (bind / "data" / "a.txt").write_text("alpha", encoding="utf-8")
            runtime = root / "runtime"
            runtime.mkdir()
            (runtime / "config.toml").write_text("version = 1", encoding="utf-8")
            containers = [
                container_doc("mega2", running=False, policy="no"),
                container_doc("rustfs", running=False, policy="no"),
            ]
            # The fence records the pre-stop policy that recovery must put back.
            recorded = [
                container_doc("mega2", policy="unless-stopped"),
                container_doc("rustfs", running=False, policy="unless-stopped"),
            ]
            for live, snap in zip(containers, recorded):
                live["Id"] = snap["Id"]
            pg = FakePg("mega2")
            project = FakePg("project", oid=202, bound=False)
            state = br.lock_external_pg(pg, ["mega2", "project"], ["mega2_app"], ["mega2", "project"])
            fence = br.fence_state_document("tx-e2e", recorded, state)
            docker = FakeDocker({doc["Name"].lstrip("/"): doc for doc in containers})
            br.write_rollback_compose(root, fence, "tx-e2e")

            def export():
                pg.pending = 1
                return None

            with self.assertRaises(br.BackupError) as caught:
                br.run_guarded_export(
                    docker, fence, pg=pg, managed_dbs=["mega2", "project"], managed_roles=["mega2_app"],
                    bind_root=bind, mega2_root=runtime, identity_path=root / br.PG_IDENTITY_FILE,
                    export_phase=export, barrier=CLOSED_BARRIER, connect=connect_map(pg, project),
                    recovery=lambda: br.recover_backup_failure(docker, root, fence, "tx-e2e"),
                )
            self.assertEqual(caught.exception.code, "EXTERNAL_PG_PREPARED_XACTS_PRESENT")
            self.assertTrue(caught.exception.recovery["pg_restored"])
            self.assertTrue(caught.exception.recovery["services_recovered"])
            self.assertTrue(any(call[0] == "compose" and "up" in call for call in docker.calls))
            self.assertNotEqual(docker.containers["mega2"]["Id"], "cid-mega2")
            self.assertEqual(docker.containers["mega2"]["HostConfig"]["RestartPolicy"]["Name"], "unless-stopped")


class StatefulDocker(FakeDocker):
    """A fake whose stop/start/update really change the recorded state."""

    def __init__(self, containers, *, recreate=True):
        super().__init__(containers, recreate=recreate)
        self.export_servers = {}
        self.images = {}
        self.volumes = {}
        self.lock_containers = {}
        self.export_role = "mega2"
        self.export_cluster = "7000000000000000001"
        self.export_oids = {"mega2": "101", "project": "202"}
        self.on_stop = None

    def _typed_container(self, ref):
        name = self._find(ref)
        if name is not None:
            return 0, json.dumps([self.containers[name]]), ""
        record = self.export_servers.get(ref)
        if record is not None:
            return 0, json.dumps([record]), ""
        return 1, "", "no such container"

    def run(self, argv):
        argv = [str(part) for part in argv]
        self.calls.append(argv)
        if argv[0] == "inspect" and len(argv) == 4 and argv[1] == "--type" and argv[2] == "container":
            return self._typed_container(argv[3])
        if argv[0] == "volume" and len(argv) >= 3 and argv[1] == "inspect":
            doc = self.volumes.get(argv[2])
            if doc is None:
                return 1, "", "no such volume"
            return 0, json.dumps([doc]), ""
        if argv[0] == "images":
            return 0, "".join("%s\n" % ref for ref in sorted(self.tags)), ""
        if argv[0] == "inspect" and len(argv) == 2:
            name = self._find(argv[1])
            if name is not None:
                return 0, json.dumps([self.containers[name]]), ""
            return 1, "", "no such container"
        if argv[0] == "ps":
            project = None
            service = None
            for index, part in enumerate(argv):
                if part == "--filter" and index + 1 < len(argv):
                    raw_filter = argv[index + 1]
                    project_prefix = "label=com.docker.compose.project="
                    service_prefix = "label=com.docker.compose.service="
                    if raw_filter.startswith(project_prefix):
                        project = raw_filter[len(project_prefix):]
                    if raw_filter.startswith(service_prefix):
                        service = raw_filter[len(service_prefix):]
            found = []
            for name, doc in self.containers.items():
                labels = ((doc.get("Config") or {}).get("Labels") or {})
                if project and labels.get("com.docker.compose.project") != project:
                    continue
                if service and labels.get("com.docker.compose.service") != service and name != service:
                    continue
                found.append(doc.get("Id") or name)
            return 0, "".join(item + "\n" for item in found), ""
        if argv[0] == "image" and argv[1] == "inspect":
            tag = argv[2] if len(argv) > 2 else ""
            if tag in self.tags:
                image_id = self.tags[tag]
                return 0, json.dumps([{"Id": image_id, "RepoTags": [tag]}]), ""
            if tag in self.images:
                return 0, json.dumps([{"Id": self.images[tag], "RepoTags": [tag]}]), ""
            return 1, "", "no such image"
        if argv[0] == "image" and argv[1] == "rm":
            self.tags.pop(argv[2], None)
            return 0, "", ""
        if argv[0] == "tag":
            self.tags[argv[2]] = argv[1]
            return 0, "", ""
        if argv[0] == "update":
            name = self._find(argv[-1])
            self.containers[name]["HostConfig"]["RestartPolicy"]["Name"] = argv[1].split("=", 1)[1]
            return 0, "", ""
        if argv[0] == "stop":
            name = self._find(argv[-1])
            self.containers[name]["State"]["Running"] = False
            self.containers[name]["State"]["Status"] = "exited"
            if callable(self.on_stop):
                self.on_stop(name)
            return 0, "", ""
        if argv[0] == "start":
            name = self._find(argv[-1])
            self.containers[name]["State"]["Running"] = True
            self.containers[name]["State"]["Status"] = "running"
            return 0, "", ""
        if argv[0] == "run" and "-d" in argv and "--name" in argv and str(argv[argv.index("--name") + 1]).startswith("mega2-lock-"):
            name = argv[argv.index("--name") + 1]
            labels = {}
            for index, part in enumerate(argv):
                if part == "--label" and index + 1 < len(argv):
                    key, _, value = argv[index + 1].partition("=")
                    labels[key] = value
            cid = hashlib.sha256(("%s|%s" % (name, labels.get("com.mega2.lock_token", ""))).encode("utf-8")).hexdigest()
            record = {
                "Id": cid,
                "Name": "/" + name,
                "Image": "mega2-anchor:local",
                "Config": {"Labels": labels, "Image": "mega2-anchor:local"},
                "State": {"Running": True, "Status": "running"},
                "HostConfig": {"RestartPolicy": {"Name": "always"}},
            }
            self.lock_containers[name] = record
            self.containers[name] = record
            return 0, cid + "\n", ""
        if argv[0] == "run" and "-d" in argv and "--name" in argv and "postgres" in argv:
            if "--network" not in argv or argv[argv.index("--network") + 1] != "none":
                return 1, "", "isolated postgres must use --network none"
            name = argv[argv.index("--name") + 1]
            existing = self.containers.get(name)
            if existing is not None:
                existing_owner = ((existing.get("Config") or {}).get("Labels") or {}).get("mega2.backup.owner")
                wanted = ""
                if "--label" in argv:
                    wanted = argv[argv.index("--label") + 1].split("=", 1)[-1]
                if existing_owner != wanted:
                    return 1, "", 'Conflict. The container name "/%s" is already in use' % name
            copy_dir = None
            socket_dir = None
            out_dir = None
            writable = False
            for index, part in enumerate(argv):
                if part != "-v" or index + 1 >= len(argv):
                    continue
                spec = argv[index + 1]
                source, _, rest = spec.partition(":")
                if rest.endswith(":rw") and ":/var/lib/postgresql/data:" in spec:
                    copy_dir = source
                    writable = spec.endswith(":rw")
                if ":/var/run/postgresql:" in spec:
                    socket_dir = source
                if spec.endswith(":/export:rw"):
                    out_dir = source
            if not writable or copy_dir is None or socket_dir is None or out_dir is None:
                return 1, "", "isolated postgres requires a writable PGDATA copy"
            if not Path(copy_dir).is_dir():
                return 1, "", "missing PGDATA copy"
            Path(socket_dir).mkdir(parents=True, exist_ok=True)
            Path(socket_dir, ".s.PGSQL.5432").write_text("", encoding="utf-8")
            name = argv[argv.index("--name") + 1]
            owner = ""
            if "--label" in argv:
                label = argv[argv.index("--label") + 1]
                owner = label.split("=", 1)[-1]
            server_id = "export-" + name
            record = {
                "socket": socket_dir,
                "out": out_dir,
                "ready": True,
                "Id": server_id,
                "Name": "/" + name,
                "Config": {"Labels": {"mega2.backup.owner": owner}},
                "State": {"Running": True, "Status": "running"},
            }
            self.export_servers[name] = record
            self.export_servers[server_id] = record
            self.containers[name] = record
            return 0, server_id + "\n", ""
        if argv[0] == "exec" and len(argv) >= 3 and argv[2] == "pg_isready":
            server = self.export_servers.get(argv[1])
            if not server or not server.get("ready"):
                return 1, "", "no server listening"
            if "-U" in argv and argv[argv.index("-U") + 1] != self.export_role:
                return 1, "", 'FATAL:  role "%s" does not exist' % argv[argv.index("-U") + 1]
            return 0, "accepting connections\n", ""
        if argv[0] == "exec" and "psql" in argv:
            server = self.export_servers.get(argv[1])
            if not server or not server.get("ready"):
                return 1, "", "no server listening"
            if "-U" in argv and argv[argv.index("-U") + 1] != self.export_role:
                return 1, "", 'FATAL:  role "%s" does not exist' % argv[argv.index("-U") + 1]
            database = argv[argv.index("-d") + 1]
            sql = argv[-1]
            if "system_identifier" in sql:
                return 0, self.export_cluster + "\n", ""
            if "pg_database" in sql and "oid" in sql:
                return 0, self.export_oids.get(database, "101") + "\n", ""
            return 0, database + "\n", ""
        if argv[0] == "exec" and "pg_dump" in argv:
            server = self.export_servers.get(argv[1])
            if not server or not server.get("ready"):
                return 1, "", "pg_dump has no serving postgres"
            if "-U" in argv and argv[argv.index("-U") + 1] != self.export_role:
                return 1, "", 'FATAL:  role "%s" does not exist' % argv[argv.index("-U") + 1]
            database = argv[argv.index("-d") + 1]
            Path(server["out"]).mkdir(parents=True, exist_ok=True)
            Path(server["out"], "%s.sql" % database).write_text(DUMP_SQL, encoding="utf-8")
            return 0, "", ""
        if argv[0] == "run" and "--entrypoint" in argv and "pg_dump" in argv:
            return 1, "", "pg_dump requires a serving postgres on the copied PGDATA"
        if argv[0] == "run" and "--network" in argv:
            mode = argv[argv.index("--network") + 1]
            if mode.startswith("container:"):
                donor = self._find(mode.split(":", 1)[1])
                if donor is None or not self.containers[donor]["State"]["Running"]:
                    return 1, "", "cannot join network of a stopped container"
        if argv[0] == "rm" and "-f" in argv:
            ref = argv[-1]
            record = self.export_servers.pop(ref, None)
            if record is not None:
                self.export_servers.pop(record.get("Id"), None)
                self.export_servers.pop((record.get("Name") or "").lstrip("/"), None)
                self.containers.pop((record.get("Name") or "").lstrip("/"), None)
            for key, doc in list(self.lock_containers.items()):
                if key == ref or doc.get("Id") == ref:
                    self.lock_containers.pop(key, None)
                    self.containers.pop(key, None)
            return 0, "", ""
        if argv[0] == "compose":
            raise AssertionError("recovery must not recreate containers through compose up")
        return 0, "", ""


def restore_probe_rows(dump_text):
    rows = []
    for line in dump_text.splitlines():
        if line.startswith("INSERT INTO backup_probe VALUES"):
            payload = line.split("VALUES", 1)[1].strip().rstrip(";")
            ident, note = payload.strip("()").split(",", 1)
            rows.append({"id": int(ident.strip()), "note": note.strip().strip("'")})
    return rows


class BackupRunTests(unittest.TestCase):
    def build(self, tmp):
        root = Path(tmp)
        bind = root / "bind"
        (bind / "data").mkdir(parents=True)
        (bind / "data" / "a.txt").write_text("alpha", encoding="utf-8")
        runtime = root / "runtime"
        runtime.mkdir()
        (runtime / "config.toml").write_text("version = 1", encoding="utf-8")
        pgdata = root / "pgdata"
        pgdata.mkdir()
        (pgdata / "PG_VERSION").write_text("16\n", encoding="utf-8")
        redis = root / "redis"
        redis.mkdir()
        (redis / "dump.rdb").write_bytes(b"RDB-BACKUP")
        rustfs = root / "rustfs"
        rustfs.mkdir()
        (rustfs / "object.bin").write_bytes(b"rustfs-object")
        document = manifest_mod.new_manifest("dep-dl131", "mega2", root)
        (root / "deployment-manifest.json").write_text(json.dumps(document), encoding="utf-8")
        authority_dir = root / ".mega2-local-authority"
        (authority_dir / "mega2").mkdir(parents=True)
        record = authority_dir / "mega2" / manifest_mod.LOCAL_AUTHORITY_NAME
        record.write_text(json.dumps({
            "deployment_id": "dep-dl131",
            "project": "mega2",
            "authority_root": str(root),
            "pin_volume": "mega2-auth-mega2",
            "pin_mount": manifest_mod.PIN_MOUNT_TARGET,
            "readonly": True,
            "compose_reference": manifest_mod.compose_authority_reference("mega2"),
        }), encoding="utf-8")
        os.chmod(record, 0o600)
        containers = [container_doc("mega2"), container_doc("rustfs", running=False)]
        postgres = container_doc("postgres")
        postgres["Config"]["Env"] = ["POSTGRES_USER=mega2", "POSTGRES_DB=mega2"]
        postgres["Config"]["Labels"] = {
            "com.docker.compose.project": "mega2",
            "com.docker.compose.service": "postgres",
        }
        postgres["HostConfig"]["Binds"] = ["%s:/var/lib/postgresql:rw" % pgdata]
        docker = StatefulDocker({doc["Name"].lstrip("/"): doc for doc in containers + [postgres]})
        docker.images["mega2-anchor:local"] = "sha256:" + "a" * 64
        docker.volumes["mega2-auth-mega2"] = {
            "Name": "mega2-auth-mega2",
            "Labels": manifest_mod.expected_labels("mega2", "dep-dl131", str(root)),
        }
        docker.containers["mega2-auth-mega2"] = {
            "Id": "b" * 64,
            "Name": "/mega2-auth-mega2",
            "Image": "mega2-anchor:local",
            "Config": {
                "Image": "mega2-anchor:local",
                "Labels": manifest_mod.expected_labels("mega2", "dep-dl131", str(root)),
            },
            "State": {"Running": True, "Status": "running"},
            "HostConfig": {"RestartPolicy": {"Name": "always"}},
            "Mounts": [{
                "Type": "volume",
                "Name": "mega2-auth-mega2",
                "Destination": manifest_mod.PIN_MOUNT_TARGET,
                "RW": False,
            }],
        }
        docker.on_stop = lambda name: (
            (pgdata / "postmaster.pid").unlink()
            if name == "postgres" and (pgdata / "postmaster.pid").is_file()
            else None
        )
        mega2 = FakePg("mega2", oid=101, bound=True)
        project = FakePg("project", oid=202, bound=False)
        fence = br.fence_state_document("tx-run", containers, {})
        archive = root / "out.tar.gz"
        drivers = {
            "docker": docker,
            "pg": mega2,
            "connect": connect_map(mega2, project),
            "authority_root": root,
            "fence_state": fence,
            "tx_id": "tx-run",
            "archive_path": archive,
            "bind_root": bind,
            "mega2_root": runtime,
            "managed_dbs": ["mega2", "project"],
            "managed_roles": ["mega2_app"],
            "apply_order": ["mega2", "project"],
            "manifest_path": str(root / "deployment-manifest.json"),
            "pgdata": pgdata,
            "redis_dir": redis,
            "rustfs_dir": rustfs,
            "pg_image": "postgres:16",
            "pg_role": None,
            "anchor_image": "mega2-anchor:local",
            "environ": {"MEGA2_LOCAL_AUTHORITY_DIR": str(authority_dir)},
        }
        return drivers, docker, mega2, fence, archive

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.chmod(self.tmp.name, 0o700)
        self.addCleanup(self.tmp.cleanup)

    def test_dl131_success_restores_pg_then_restarts_only_running(self):
        drivers, docker, pg, fence, archive = self.build(self.tmp.name)
        result = br.run_backup(**drivers)
        self.assertTrue(result["ok"])
        self.assertTrue(archive.is_file())
        self.assertEqual(result["restarted"], ["mega2"])
        self.assertFalse(docker.containers["rustfs"]["State"]["Running"])
        self.assertEqual(
            pg.executed[-2:],
            ['GRANT CONNECT ON DATABASE "project" TO PUBLIC', 'GRANT CONNECT ON DATABASE "mega2" TO PUBLIC'],
        )
        self.assertFalse(any("FROM mega2_app" in sql or "FROM project" in sql for sql in pg.executed))
        self.assertFalse(br.fence_state_path(self.tmp.name).exists())
        self.assertFalse(br.rollback_compose_path(self.tmp.name, "tx-run").exists())
        self.assertFalse(br.lock_state_path(self.tmp.name).exists())
        self.assertFalse((Path(self.tmp.name) / ".backup-export-tx-run").exists())
        self.assertFalse((Path(self.tmp.name) / ".backup-stage-tx-run").exists())
        self.assertEqual(docker.tags, {})
        self.assertEqual(docker.containers["mega2"]["HostConfig"]["RestartPolicy"]["Name"], "unless-stopped")
        self.assertTrue(any(call[:1] == ["run"] and "--network" in call and "none" in call for call in docker.calls))
        self.assertTrue(any(call[:1] == ["run"] and "-d" in call and "postgres" in call for call in docker.calls))
        self.assertFalse(any(call[:1] == ["run"] and "--network" in call and str(call[call.index("--network") + 1]).startswith("container:") for call in docker.calls))
        with tarfile.open(archive, "r:gz") as packed:
            names = set(packed.getnames())
            archived = json.loads(packed.extractfile(br.PG_IDENTITY_FILE).read().decode("utf-8"))
            dump = packed.extractfile("pg/mega2.export").read()
            project_dump = packed.extractfile("pg/project.export").read()
        self.assertIn("runtime/config.toml", names)
        self.assertIn("pg/mega2.export", names)
        self.assertIn("pg/project.export", names)
        self.assertIn("redis/dump.rdb", names)
        self.assertTrue(any(name.startswith("rustfs/") for name in names))
        self.assertEqual(archived["databases"]["mega2"]["oid"], 101)
        self.assertEqual(archived["databases"]["project"]["oid"], 202)
        self.assertNotIn(b"managed-export", dump)
        self.assertIn(b"PostgreSQL database dump", dump)
        self.assertIn(b"CREATE TABLE backup_probe", dump)
        restored = restore_probe_rows(dump.decode("utf-8"))
        self.assertEqual(restored, [{"id": 1, "note": "recovered-row"}])
        self.assertEqual(restore_probe_rows(project_dump.decode("utf-8"))[0]["note"], "recovered-row")

    def test_dl131_failure_keeps_stopped_services_stopped(self):
        drivers, docker, pg, fence, archive = self.build(self.tmp.name)
        drivers["export_phase"] = lambda staged: (_ for _ in ()).throw(OSError("export failed"))
        with self.assertRaises(OSError):
            br.run_backup(**drivers)
        self.assertFalse(any(call[0] == "compose" for call in docker.calls))
        self.assertTrue(any(call[:1] == ["start"] and call[-1] in ("mega2", "cid-mega2") for call in docker.calls))
        self.assertFalse(any(call[:1] == ["start"] and call[-1] in ("rustfs", "cid-rustfs") for call in docker.calls))
        self.assertFalse(docker.containers["rustfs"]["State"]["Running"])
        self.assertFalse(archive.exists())
        self.assertFalse(br.fence_state_path(self.tmp.name).exists())
        self.assertFalse(br.rollback_compose_path(self.tmp.name, "tx-run").exists())

    def test_dl131_second_tag_failure_leaves_zero_tags(self):
        drivers, docker, pg, fence, archive = self.build(self.tmp.name)
        original = docker.run

        def fail_rustfs(argv):
            if argv[0] == "tag" and str(argv[2]).endswith("rustfs"):
                docker.calls.append([str(part) for part in argv])
                return 1, "", "tag failed"
            return original(argv)

        docker.run = fail_rustfs
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "ROLLBACK_TAG_FAILED")
        self.assertEqual(docker.tags, {})
        self.assertFalse(br.fence_state_path(self.tmp.name).exists())
        self.assertFalse(archive.exists())

    def test_dl131_pre_existing_archive_survives_an_early_refusal(self):
        drivers, docker, pg, fence, archive = self.build(self.tmp.name)
        archive.write_bytes(b"previous")
        pg.pending = 1
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "BACKUP_ARCHIVE_EXISTS")
        self.assertEqual(archive.read_bytes(), b"previous")
        self.assertEqual(docker.calls, [])

    def test_dl131_partial_lock_failure_restores_the_applied_prefix(self):
        drivers, docker, pg, fence, archive = self.build(self.tmp.name)
        original = pg.execute
        state = {"revokes": 0}

        def fail_second(sql, params=()):
            if sql.startswith("REVOKE"):
                state["revokes"] += 1
                if state["revokes"] == 2:
                    raise RuntimeError("acl failure")
            return original(sql, params)

        pg.execute = fail_second
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_LOCK_PARTIAL")
        self.assertIn('GRANT CONNECT ON DATABASE "mega2" TO PUBLIC', pg.executed)
        self.assertIn('GRANT CONNECT ON DATABASE "project" TO PUBLIC', pg.executed)
        self.assertFalse(archive.exists())

    def test_dl131_missing_rollback_compose_preserves_recovery_evidence(self):
        drivers, docker, pg, fence, archive = self.build(self.tmp.name)

        def export(staged):
            br.rollback_compose_path(self.tmp.name, "tx-run").unlink()
            raise OSError("export failed")

        drivers["export_phase"] = export
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "BACKUP_RECOVERY_INCOMPLETE")
        self.assertTrue(br.fence_state_path(self.tmp.name).is_file())
        self.assertTrue(docker.tags)

    def test_dl131_competing_fence_is_not_unlinked(self):
        drivers, docker, pg, fence, archive = self.build(self.tmp.name)
        other = dict(fence)
        other["tx_id"] = "tx-other"
        br.acquire_fence(self.tmp.name, other)
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "RESIDUAL_FENCE_STATE")
        self.assertTrue(br.fence_state_path(self.tmp.name).is_file())
        self.assertEqual(json.loads(br.fence_state_path(self.tmp.name).read_text())["tx_id"], "tx-other")
        self.assertEqual(docker.tags, {})
        self.assertEqual(pg.executed, [])
        self.assertFalse(archive.exists())

    def test_dl131_export_without_output_cannot_report_success(self):
        drivers, docker, pg, fence, archive = self.build(self.tmp.name)
        drivers["export_phase"] = lambda staged: None
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "BACKUP_OUTPUT_INCOMPLETE")
        self.assertFalse(archive.exists())

    def test_dl131_drain_phase_two_pc_refusal_recovers(self):
        drivers, docker, pg, fence, archive = self.build(self.tmp.name)
        original = docker.run

        def pending_after_stop(argv):
            result = original(argv)
            if argv and argv[0] == "stop":
                pg.pending = 1
            return result

        docker.run = pending_after_stop
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_PREPARED_XACTS_PRESENT")
        self.assertIn("phase=drain", str(caught.exception))
        self.assertFalse(archive.exists())
        self.assertIn('GRANT CONNECT ON DATABASE "mega2" TO PUBLIC', pg.executed)
        self.assertTrue(any(call[:1] == ["start"] and call[-1] in ("mega2", "cid-mega2") for call in docker.calls))
        self.assertFalse(any(call[:1] == ["start"] and call[-1] in ("rustfs", "cid-rustfs") for call in docker.calls))

    def test_dl131_cli_dry_run_emits_a_real_preflight(self):
        drivers, docker, pg, fence, archive = self.build(self.tmp.name)
        out, err = io.StringIO(), io.StringIO()
        code = br.cli(["--dry-run", str(archive)], out=out, err=err, drivers=drivers)
        self.assertEqual(code, 0, err.getvalue())
        lines = out.getvalue().splitlines()
        self.assertEqual(lines[0], "BACKUP_DRY_RUN_PREFLIGHT")
        payload = json.loads(lines[-1])
        self.assertFalse(payload["committed"])
        self.assertEqual(payload["archive"], str(archive))
        names = [check["check"] for check in payload["preflight"]["checks"]]
        self.assertIn("destination_absent", names)
        self.assertIn("parent_writable", names)
        self.assertIn("fence_state_absent", names)
        self.assertIn("lock_state_absent", names)
        self.assertIn("export_sources", names)
        self.assertTrue(payload["preflight"]["ok"])
        self.assertFalse(archive.exists())

    def test_dl131_dry_run_refuses_where_the_real_run_must_refuse(self):
        drivers, docker, pg, fence, archive = self.build(self.tmp.name)
        br.fence_state_path(self.tmp.name).write_text('{"tx_id": "tx-other"}\n', encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        code = br.cli(["--dry-run", str(archive)], out=out, err=err, drivers=drivers)
        self.assertEqual(code, 2)
        payload = json.loads(out.getvalue().splitlines()[-1])
        self.assertFalse(payload["preflight"]["ok"])
        residual = [item for item in payload["preflight"]["checks"] if item["check"] == "fence_state_absent"][0]
        self.assertFalse(residual["ok"])
        self.assertFalse(archive.exists())

        residual_dir = Path(self.tmp.name) / "residual"
        residual_dir.mkdir()
        os.chmod(residual_dir, 0o700)
        drivers, docker, pg, fence, archive = self.build(residual_dir)
        br.lock_state_path(residual_dir).write_text('{"uncertain": true}\n', encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        code = br.cli(["--dry-run", str(archive)], out=out, err=err, drivers=drivers)
        self.assertEqual(code, 2)
        payload = json.loads(out.getvalue().splitlines()[-1])
        self.assertFalse(payload["preflight"]["ok"])

        unwired = Path(self.tmp.name) / "unwired"
        unwired.mkdir()
        os.chmod(unwired, 0o700)
        drivers, docker, pg, fence, archive = self.build(unwired)
        drivers["pgdata"] = None
        out, err = io.StringIO(), io.StringIO()
        code = br.cli(["--dry-run", str(archive)], out=out, err=err, drivers=drivers)
        self.assertEqual(code, 2)
        payload = json.loads(out.getvalue().splitlines()[-1])
        self.assertFalse(payload["preflight"]["ok"])
        sources = [item for item in payload["preflight"]["checks"] if item["check"] == "export_sources"][0]
        self.assertEqual(sources["missing"], ["pgdata"])

    def test_dl131_cli_binds_the_parsed_destination(self):
        drivers, docker, pg, fence, archive = self.build(self.tmp.name)
        out, err = io.StringIO(), io.StringIO()
        code = br.cli([str(archive)], out=out, err=err, drivers=drivers)
        self.assertEqual(code, 0, err.getvalue())
        self.assertTrue(archive.is_file())
        self.assertEqual(json.loads(out.getvalue())["archive"], str(archive))
        err = io.StringIO()
        self.assertEqual(br.cli(["--keep-stopped"], err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "DEPRECATED_FLAG_REJECTED")
        err = io.StringIO()
        self.assertEqual(br.cli(["verify", "x.tar.gz"], err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "BACKUP_VERIFY_NOT_YET_ENABLED")

    def test_dl131_gate_is_a_single_open_binding(self):
        source = Path(br.__file__).read_text(encoding="utf-8")
        self.assertEqual(source.count("BACKUP_CLI_OPEN = "), 1)
        self.assertIs(br.BACKUP_CLI_OPEN, True)
        self.assertIs(br.BACKUP_VERIFY_CLI_OPEN, False)
        from deploy_local.py import app
        self.assertIsNone(app.evaluate_gate(["backup"]))
        self.assertEqual(app.evaluate_gate(["backup"], unlocked=()), "BACKUP_NOT_YET_ENABLED")
        self.assertIn(131, app.DELIVERED_CLOSURES)
        self.assertIn("BACKUP_NOT_YET_ENABLED", app.LIFECYCLE_HANDLERS)

    def test_dl131_public_dispatch_opens_dry_run_and_rejects_keep_stopped(self):
        from deploy_local.py import app
        import contextlib
        err = io.StringIO()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = app.cli_main(["--non-interactive", "backup", "--dry-run"], stdout=out, stderr=err)
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn("BACKUP_DRY_RUN_PREFLIGHT", out.getvalue())
        err = io.StringIO()
        code = app.cli_main(["backup", "--keep-stopped", "/tmp/dl131-out.tar.gz"], stderr=err)
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "DEPRECATED_FLAG_REJECTED")
        err = io.StringIO()
        code = app.cli_main(["backup", "verify", "/nonexistent.tar.gz"], stderr=err)
        self.assertEqual(code, 78)
        self.assertIn("BACKUP_VERIFY_NOT_YET_ENABLED", err.getvalue())

    def test_dl131_partial_stop_recovers_the_service_already_stopped(self):
        drivers, docker, pg, fence, archive = self.build(self.tmp.name)
        original = docker.run

        def fail_rustfs(argv):
            if argv[:1] == ["stop"] and argv[-1] in ("rustfs", "cid-rustfs"):
                docker.calls.append([str(part) for part in argv])
                docker.containers["rustfs"]["State"]["Running"] = False
                docker.containers["rustfs"]["State"]["Status"] = "exited"
                return 1, "", "stop failed"
            return original(argv)

        docker.run = fail_rustfs
        with self.assertRaises(br.BackupError):
            br.run_backup(**drivers)
        self.assertTrue(docker.containers["mega2"]["State"]["Running"])
        self.assertTrue(any(call[:1] == ["start"] and call[-1] in ("mega2", "cid-mega2") for call in docker.calls))
        self.assertFalse(archive.exists())

    def test_dl131_late_two_pc_deletes_the_partial_and_restores(self):
        drivers, docker, pg, fence, archive = self.build(self.tmp.name)

        def export(staged):
            Path(staged).write_bytes(b"partial")
            pg.pending = 1

        drivers["export_phase"] = export
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_PREPARED_XACTS_PRESENT")
        self.assertIn("phase=tail", str(caught.exception))
        self.assertFalse(archive.exists())
        self.assertFalse(list(Path(self.tmp.name).glob("**/*.partial")))
        self.assertIn('GRANT CONNECT ON DATABASE "mega2" TO PUBLIC', pg.executed)
        self.assertTrue(any(call[:1] == ["start"] and call[-1] in ("mega2", "cid-mega2") for call in docker.calls))
        self.assertFalse(br.fence_state_path(self.tmp.name).exists())
        self.assertEqual(docker.tags, {})

    def test_dl131_absent_service_is_never_started(self):
        drivers, docker, pg, fence, archive = self.build(self.tmp.name)
        fence["absent_services"] = ["web"]
        drivers["fence_state"] = fence
        result = br.run_backup(**drivers)
        self.assertTrue(result["ok"])
        self.assertFalse(any(call[:1] == ["start"] and call[-1] == "web" for call in docker.calls))
        self.assertFalse(any(call[0] == "compose" for call in docker.calls))

    def test_dl131_non_boolean_running_is_refused_before_docker(self):
        drivers, docker, pg, fence, archive = self.build(self.tmp.name)
        fence["services"]["mega2"]["running"] = "yes"
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "BACKUP_WAS_RUNNING_INVALID")
        self.assertEqual(docker.calls, [])

    def test_dl131_runtime_error_still_restores_pg_and_services(self):
        drivers, docker, pg, fence, archive = self.build(self.tmp.name)
        drivers["export_phase"] = lambda staged: (_ for _ in ()).throw(RuntimeError("driver failed"))
        with self.assertRaises(RuntimeError):
            br.run_backup(**drivers)
        self.assertIn('GRANT CONNECT ON DATABASE "mega2" TO PUBLIC', pg.executed)
        self.assertTrue(any(call[:1] == ["start"] and call[-1] in ("mega2", "cid-mega2") for call in docker.calls))
        self.assertFalse(br.fence_state_path(self.tmp.name).exists())

    def test_dl131_stale_lock_state_is_left_untouched(self):
        drivers, docker, pg, fence, archive = self.build(self.tmp.name)
        stale = br.lock_state_path(self.tmp.name)
        stale.write_text('{"apply_order":["mega2"],"preimage":{"mega2":{"public_connect":true}},"applied":["mega2"]}\n', encoding="utf-8")
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "BACKUP_LOCK_STATE_PRESENT")
        self.assertTrue(stale.is_file())
        self.assertEqual(docker.calls, [])
        self.assertEqual(pg.executed, [])

    def test_dl131_site_drivers_wire_pg_when_the_dsn_is_set(self):
        previous = os.environ.get("MEGA_BACKUP_PG_DSN")
        os.environ["MEGA_BACKUP_PG_DSN"] = "postgresql://backup@127.0.0.1/mega2"
        try:
            drivers = br.site_drivers()
        finally:
            if previous is None:
                os.environ.pop("MEGA_BACKUP_PG_DSN", None)
            else:
                os.environ["MEGA_BACKUP_PG_DSN"] = previous
        self.assertIsNotNone(drivers["pg"])
        self.assertTrue(callable(drivers["connect"]))
        self.assertIn("authority_root", drivers)
        self.assertIn("managed_dbs", drivers)
        previous_deploy = os.environ.get("MEGA2_DEPLOY_DIR")
        previous_project = os.environ.get("MEGA_BACKUP_PROJECT")
        os.environ["MEGA2_DEPLOY_DIR"] = str(Path(self.tmp.name) / "deploy")
        os.environ["MEGA_BACKUP_PROJECT"] = "mega2"
        try:
            shaped = br.site_drivers()
        finally:
            if previous_deploy is None:
                os.environ.pop("MEGA2_DEPLOY_DIR", None)
            else:
                os.environ["MEGA2_DEPLOY_DIR"] = previous_deploy
            if previous_project is None:
                os.environ.pop("MEGA_BACKUP_PROJECT", None)
            else:
                os.environ["MEGA_BACKUP_PROJECT"] = previous_project
        self.assertEqual(shaped["authority_root"], str(Path(self.tmp.name) / "deploy" / "secrets" / "mega2"))
        self.assertEqual(shaped["manifest_path"], str(Path(shaped["authority_root"]) / "deployment-manifest.json"))

    def test_dl131_canonical_preflight_keeps_the_original_signature(self):
        self.assertTrue(callable(br.canonical_preflight))
        source = Path(br.__file__).read_text(encoding="utf-8")
        self.assertEqual(source.count("def canonical_preflight("), 1)
        self.assertIn("def preview_backup_destination(", source)

    def test_dl131_existing_destination_directory_keeps_its_mode(self):
        drivers, docker, pg, fence, archive = self.build(self.tmp.name)
        parent = Path(self.tmp.name) / "dest"
        parent.mkdir()
        os.chmod(parent, 0o755)
        archive = parent / "out.tar.gz"
        drivers["archive_path"] = archive
        result = br.run_backup(**drivers)
        self.assertTrue(result["ok"])
        self.assertEqual(stat.S_IMODE(parent.stat().st_mode), 0o755)

    def test_dl131_invalid_destination_dry_run_is_nonzero(self):
        drivers, docker, pg, fence, archive = self.build(self.tmp.name)
        archive.write_bytes(b"previous")
        out, err = io.StringIO(), io.StringIO()
        code = br.cli(["--dry-run", str(archive)], out=out, err=err)
        self.assertNotEqual(code, 0)
        self.assertIn("BACKUP_DRY_RUN_PREFLIGHT", out.getvalue())
        self.assertEqual(archive.read_bytes(), b"previous")

    def test_dl131_dsn_selects_the_named_database(self):
        self.assertEqual(
            br.dsn_for_database("postgresql://backup@127.0.0.1/mega2?sslmode=disable", "project"),
            "postgresql://backup@127.0.0.1/project?sslmode=disable",
        )
        self.assertEqual(
            br.dsn_for_database("host=127.0.0.1 dbname=mega2", "project"),
            "host=127.0.0.1 dbname=project",
        )
        self.assertEqual(
            br.dsn_for_database("postgres://u:p@h?host=/run/pg", "mega2"),
            "postgres://u:p@h/mega2?host=/run/pg",
        )
        self.assertEqual(
            br.dsn_for_database("host=127.0.0.1 password='a  b' dbname=mega2", "project"),
            "host=127.0.0.1 password='a  b' dbname=project",
        )

    def test_dl131_mutating_backup_captures_the_live_fence(self):
        drivers, docker, pg, fence, archive = self.build(self.tmp.name)
        drivers["fence_state"] = None
        drivers["tx_id"] = None
        drivers["services"] = ["mega2", "rustfs"]
        filled = br.complete_site_drivers(drivers)
        self.assertTrue(filled["tx_id"])
        self.assertEqual(sorted(filled["fence_state"]["services"]), ["mega2", "rustfs"])
        self.assertIs(filled["fence_state"]["services"]["mega2"]["running"], True)
        self.assertIs(filled["fence_state"]["services"]["rustfs"]["running"], False)


class Dl131HardeningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.chmod(self.tmp.name, 0o700)
        self.addCleanup(self.tmp.cleanup)
        self.fixture = BackupRunTests()
        self.fixture.tmp = self.tmp

    def test_dl131_empty_roles_and_maintenance_overlap_refuse_before_sql(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        drivers["managed_roles"] = []
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_ROLE_SCOPE_EMPTY")
        self.assertEqual(pg.executed, [])
        self.assertEqual(docker.calls, [])
        overlap = Path(self.tmp.name) / "overlap"
        overlap.mkdir()
        os.chmod(overlap, 0o700)
        drivers, docker, pg, fence, archive = self.fixture.build(overlap)
        drivers["maintenance_db"] = "mega2"
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_MAINTENANCE_SCOPE")
        self.assertFalse(any(sql.startswith("REVOKE") for sql in pg.executed))
        self.assertEqual(docker.calls, [])

    def test_dl131_preflight_sql_joins_real_catalogs(self):
        self.assertIn("FROM pg_database d JOIN pg_roles r", br.REVOKE_CONNECT_SQL)
        self.assertIn("m2.rolname AS member", br.SHARED_ROLE_SQL)
        self.assertNotIn("m.rolname AS member", br.SHARED_ROLE_SQL)
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        br.run_backup(**drivers)
        queried = [sql for sql, _params in pg.queries]
        self.assertIn(REVOKE_CONNECT_SQL, queried)
        self.assertIn(SHARED_ROLE_SQL, queried)

    def test_dl131_inspect_failure_is_not_absence(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        original = docker.run

        def fail_rustfs(argv):
            if argv[:2] == ["inspect", "rustfs"]:
                docker.calls.append([str(part) for part in argv])
                return 1, "", "daemon unavailable"
            return original(argv)

        docker.run = fail_rustfs
        drivers["fence_state"] = None
        drivers["services"] = ["mega2", "rustfs"]
        with self.assertRaises(br.BackupError) as caught:
            br.complete_site_drivers(drivers)
        self.assertEqual(caught.exception.code, "BACKUP_INSPECT_FAILED")

    def test_dl131_compose_labels_resolve_renamed_rustfs(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        raw = docker.containers.pop("rustfs")
        raw["Name"] = "/mega2-rustfs"
        raw["Config"]["Labels"] = {
            "com.docker.compose.project": "mega2",
            "com.docker.compose.service": "rustfs",
        }
        docker.containers["mega2-rustfs"] = raw
        drivers["fence_state"] = None
        drivers["services"] = ["mega2", "rustfs"]
        drivers["project"] = "mega2"
        filled = br.complete_site_drivers(drivers)
        self.assertIn("mega2-rustfs", filled["fence_state"]["services"])
        self.assertNotIn("rustfs", filled["fence_state"].get("absent_services") or [])

    def test_dl131_raw_running_string_is_refused(self):
        raw = container_doc("mega2")
        raw["State"]["Running"] = "false"
        with self.assertRaises(br.BackupError) as caught:
            br.service_snapshot(raw)
        self.assertEqual(caught.exception.code, "BACKUP_WAS_RUNNING_INVALID")

    def test_dl131_lost_revoke_ack_restores_the_in_flight_database(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        original = pg.execute
        state = {"revokes": 0}

        def commit_then_interrupt(sql, params=()):
            result = original(sql, params)
            if sql.startswith("REVOKE"):
                state["revokes"] += 1
                if state["revokes"] == 1:
                    raise KeyboardInterrupt()
            return result

        pg.execute = commit_then_interrupt
        with self.assertRaises(KeyboardInterrupt):
            br.run_backup(**drivers)
        self.assertIn('GRANT CONNECT ON DATABASE "mega2" TO PUBLIC', pg.executed)
        self.assertFalse(archive.exists())

    def test_dl131_placeholder_or_empty_dump_cannot_publish(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)

        def export(staged):
            identity = Path(self.tmp.name) / br.PG_IDENTITY_FILE
            members = [
                {"name": "pg/mega2.export", "data": b'{"database": "mega2", "kind": "managed-export"}\n', "mode": 0o600},
                {"name": "pg/project.export", "data": b"", "mode": 0o600},
                {"name": br.PG_IDENTITY_FILE, "path": str(identity), "mode": 0o600},
            ]
            br.write_archive(staged, members)

        drivers["export_phase"] = export
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "BACKUP_OUTPUT_INCOMPLETE")
        self.assertFalse(archive.exists())

    def test_dl131_captured_at_mismatch_is_refused(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)

        def export(staged):
            identity_path = Path(self.tmp.name) / br.PG_IDENTITY_FILE
            captured = json.loads(identity_path.read_text(encoding="utf-8"))
            captured["captured_at"] = "1999-01-01T00:00:00Z"
            members = br.default_site_export(
                docker,
                authority_root=self.tmp.name,
                tx_id="tx-mismatch",
                bind_root=drivers["bind_root"],
                mega2_root=drivers["mega2_root"],
                managed_dbs=drivers["managed_dbs"],
                identity_path=identity_path,
                pgdata=drivers["pgdata"],
                redis_dir=drivers["redis_dir"],
                rustfs_dir=drivers["rustfs_dir"],
                pg_image=drivers["pg_image"],
                fence_state=drivers["fence_state"],
            )
            members = [item for item in members if item["name"] != br.PG_IDENTITY_FILE]
            members.append({"name": br.PG_IDENTITY_FILE, "data": json.dumps(captured), "mode": 0o600})
            br.write_archive(staged, members)

        drivers["export_phase"] = export
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "BACKUP_OUTPUT_INCOMPLETE")
        self.assertFalse(archive.exists())

    def test_dl131_preexisting_rollback_compose_is_not_deleted(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        sentinel = br.rollback_compose_path(self.tmp.name, "tx-run")
        sentinel.write_text("sentinel\n", encoding="utf-8")
        original = docker.run

        def fail_first_tag(argv):
            if argv[0] == "tag":
                docker.calls.append([str(part) for part in argv])
                return 1, "", "tag failed"
            return original(argv)

        docker.run = fail_first_tag
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "RESIDUAL_FENCE_STATE")
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "sentinel\n")
        self.assertFalse(any(call and call[0] == "tag" for call in docker.calls))

    def test_dl131_relative_backup_destination_is_rejected(self):
        from deploy_local.py import app
        code, refusal = app._parse_lifecycle(["backup", "verfy"])
        self.assertIsNone(code)
        self.assertEqual(refusal[0], "UNKNOWN_SUBCOMMAND")
        self.assertIsNone(app.evaluate_gate(["backup", "/tmp/dl131-out.tar.gz"]))

    def test_dl131_policy_restore_failure_still_starts_the_peer(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        docker.containers["rustfs"]["State"]["Running"] = True
        docker.containers["rustfs"]["State"]["Status"] = "running"
        fence["services"]["rustfs"]["running"] = True
        fence["services"]["rustfs"]["status"] = "running"
        original = docker.run

        def fail_mega2_policy(argv):
            if argv[0] == "update" and argv[-1] in ("mega2", "cid-mega2") and argv[1] != "--restart=no":
                docker.calls.append([str(part) for part in argv])
                return 1, "", "policy failed"
            if argv[0] == "run" or argv[0] in ("inspect", "ps", "image", "tag", "update", "stop", "start"):
                return original(argv)
            return original(argv)

        docker.run = fail_mega2_policy
        drivers["export_phase"] = lambda staged: (_ for _ in ()).throw(OSError("export failed"))
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "BACKUP_RECOVERY_INCOMPLETE")
        self.assertTrue(any(call[:1] == ["start"] and call[-1] in ("rustfs", "cid-rustfs") for call in docker.calls))

    def test_dl131_missing_exporter_refuses_publication(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        drivers["pgdata"] = Path(self.tmp.name) / "missing-pgdata"
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "BACKUP_EXPORTER_UNAVAILABLE")
        self.assertFalse(archive.exists())
        self.assertEqual(docker.calls, [])

    def test_dl131_preexisting_export_and_stage_dirs_are_kept(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        export_dir = Path(self.tmp.name) / ".backup-export-tx-run"
        stage_dir = Path(self.tmp.name) / ".backup-stage-tx-run"
        export_dir.mkdir()
        (export_dir / "keep").write_text("export-keep\n", encoding="utf-8")
        stage_dir.mkdir()
        (stage_dir / "keep").write_text("stage-keep\n", encoding="utf-8")
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "BACKUP_ARCHIVE_EXISTS")
        self.assertEqual((export_dir / "keep").read_text(encoding="utf-8"), "export-keep\n")
        self.assertEqual((stage_dir / "keep").read_text(encoding="utf-8"), "stage-keep\n")
        self.assertFalse(archive.exists())

        export_only = Path(self.tmp.name) / "export-only"
        export_only.mkdir()
        os.chmod(export_only, 0o700)
        drivers, docker, pg, fence, archive = self.fixture.build(export_only)
        leftover = export_only / ".backup-export-tx-run"
        leftover.mkdir()
        (leftover / "keep").write_text("still-here\n", encoding="utf-8")
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "BACKUP_ARCHIVE_EXISTS")
        self.assertEqual((leftover / "keep").read_text(encoding="utf-8"), "still-here\n")
        self.assertFalse(archive.exists())

    def test_dl131_preexisting_publish_sibling_is_kept(self):
        parent = Path(self.tmp.name)
        staged = parent / "stage.tar.gz"
        destination = parent / "out.tar.gz"
        sibling = parent / ".out.tar.gz.publish"
        staged.write_bytes(b"staged-bytes")
        sibling.write_bytes(b"foreign-sibling")
        published = br.publish_staged_archive(staged, destination)
        self.assertEqual(published, destination)
        self.assertEqual(destination.read_bytes(), b"staged-bytes")
        self.assertEqual(sibling.read_bytes(), b"foreign-sibling")
        self.assertFalse(staged.exists())

    def test_dl131_failed_export_never_starts_an_absent_service(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        fence["absent_services"] = ["web"]
        drivers["fence_state"] = fence
        drivers["export_phase"] = lambda staged: (_ for _ in ()).throw(OSError("export failed"))
        with self.assertRaises(OSError):
            br.run_backup(**drivers)
        self.assertFalse(any(call[:1] == ["start"] and call[-1] == "web" for call in docker.calls))
        self.assertFalse(any(call[0] == "compose" for call in docker.calls))
        self.assertFalse(archive.exists())

    def test_dl131_held_install_lock_excludes_backup(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        lock = Path(self.tmp.name) / "install.lock"
        lock.write_bytes(b"")
        handle = os.open(str(lock), os.O_RDWR)
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            with self.assertRaises(br.BackupError) as caught:
                br.run_backup(**drivers)
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
            os.close(handle)
        self.assertEqual(caught.exception.code, "BACKUP_INSTALL_LOCK_HELD")
        self.assertEqual(docker.calls, [])
        self.assertFalse(archive.exists())

    def test_dl131_rollback_tag_collision_and_ambiguous_inspect_refuse(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        tag = br.rollback_tag_name("tx-run", "mega2")
        docker.tags[tag] = "sha256:foreign"
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "BACKUP_ROLLBACK_TAG_EXISTS")
        self.assertEqual(docker.tags[tag], "sha256:foreign")
        self.assertFalse(archive.exists())

        other = Path(self.tmp.name) / "ambiguous"
        other.mkdir()
        os.chmod(other, 0o700)
        drivers, docker, pg, fence, archive = self.fixture.build(other)
        original = docker.run

        def ambiguous(argv):
            if argv[:2] == ["image", "inspect"]:
                docker.calls.append([str(part) for part in argv])
                return 1, "", "daemon unavailable"
            return original(argv)

        docker.run = ambiguous
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "ROLLBACK_TAG_INSPECT_FAILED")
        self.assertEqual(docker.tags, {})
        self.assertFalse(any(call and call[0] == "tag" for call in docker.calls))

    def test_dl131_success_and_failure_remove_the_export_workspace(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        result = br.run_backup(**drivers)
        self.assertTrue(result["ok"])
        self.assertFalse((Path(self.tmp.name) / ".backup-export-tx-run").exists())
        failed = Path(self.tmp.name) / "failed"
        failed.mkdir()
        os.chmod(failed, 0o700)
        drivers, docker, pg, fence, archive = self.fixture.build(failed)
        drivers["export_phase"] = lambda staged: (_ for _ in ()).throw(OSError("export failed"))
        with self.assertRaises(OSError):
            br.run_backup(**drivers)
        self.assertFalse((failed / ".backup-export-tx-run").exists())
        self.assertFalse((failed / ".backup-stage-tx-run").exists())
        self.assertFalse(br.lock_state_path(failed).exists())

    def test_dl131_final_barrier_recheck_refuses_a_restarted_container(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)

        def export(staged):
            Path(staged).write_bytes(b"partial")
            docker.containers["rustfs"]["State"]["Running"] = True
            docker.containers["rustfs"]["State"]["Status"] = "running"

        drivers["export_phase"] = export
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "BACKUP_BARRIER_OPEN")
        self.assertFalse(archive.exists())

    def test_dl131_tail_verification_refuses_bind_drift(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)

        def export(staged):
            Path(staged).write_bytes(b"partial")
            (Path(drivers["bind_root"]) / "data" / "a.txt").write_text("changed", encoding="utf-8")

        drivers["export_phase"] = export
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_VIOLATED")
        self.assertFalse(archive.exists())

    def test_dl131_exdev_publication_uses_an_owned_sibling(self):
        parent = Path(self.tmp.name)
        staged = parent / "stage.tar.gz"
        destination = parent / "out.tar.gz"
        staged.write_bytes(b"cross-device")
        original = os.link
        calls = {"n": 0}

        def fake_link(src, dst):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError(errno.EXDEV, "cross-device link")
            return original(src, dst)

        os.link = fake_link
        try:
            published = br.publish_staged_archive(staged, destination)
        finally:
            os.link = original
        self.assertEqual(published, destination)
        self.assertEqual(destination.read_bytes(), b"cross-device")
        self.assertFalse(any(path.name.endswith(".publish") for path in parent.iterdir()))

    def test_dl131_acl_array_text_keeps_public_connect(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        text = "{=Tc/postgres,postgres=CTc/postgres}"
        pg.preimage["mega2"] = text
        pg.preimage["project"] = text
        result = br.run_backup(**drivers)
        self.assertTrue(result["ok"])
        self.assertIn('GRANT CONNECT ON DATABASE "mega2" TO PUBLIC', pg.executed)
        self.assertIn('GRANT CONNECT ON DATABASE "project" TO PUBLIC', pg.executed)
        self.assertTrue(br._acl_has_public_connect(text))
        self.assertTrue(br._acl_has_public_connect(["=Tc/postgres", "postgres=CTc/postgres"]))
        with self.assertRaises(br.BackupError) as caught:
            br._acl_has_public_connect("not-an-array")
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_ACL_UNREADABLE")

    def test_dl131_site_drivers_default_to_the_installer_authority_root(self):
        previous_deploy = os.environ.get("MEGA2_DEPLOY_DIR")
        previous_project = os.environ.get("MEGA_BACKUP_PROJECT")
        os.environ.pop("MEGA2_DEPLOY_DIR", None)
        os.environ.pop("MEGA_BACKUP_PROJECT", None)
        try:
            drivers = br.site_drivers()
        finally:
            if previous_deploy is not None:
                os.environ["MEGA2_DEPLOY_DIR"] = previous_deploy
            if previous_project is not None:
                os.environ["MEGA_BACKUP_PROJECT"] = previous_project
        self.assertEqual(drivers["authority_root"], str(Path.home() / ".mega2" / "secrets" / "mega2"))

    def test_dl131_foreign_bare_container_name_is_refused(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        docker.containers["mega2"]["Config"]["Labels"] = {
            "com.docker.compose.project": "other",
            "com.docker.compose.service": "mega2",
        }
        drivers["fence_state"] = None
        drivers["services"] = ["mega2", "rustfs"]
        drivers["project"] = "mega2"
        with self.assertRaises(br.BackupError) as caught:
            br.complete_site_drivers(drivers)
        self.assertEqual(caught.exception.code, "BACKUP_CONTAINER_FOREIGN")
        self.assertEqual(docker.containers["mega2"]["State"]["Running"], True)

    def test_dl131_start_exception_still_starts_the_peer(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        docker.containers["rustfs"]["State"]["Running"] = True
        docker.containers["rustfs"]["State"]["Status"] = "running"
        fence["services"]["rustfs"]["running"] = True
        fence["services"]["rustfs"]["status"] = "running"
        original = docker.run

        def boom(argv):
            if argv[:1] == ["start"] and argv[-1] in ("mega2", "cid-mega2"):
                docker.calls.append([str(part) for part in argv])
                raise subprocess.TimeoutExpired(cmd=["docker", "start"], timeout=600)
            return original(argv)

        docker.run = boom
        drivers["export_phase"] = lambda staged: (_ for _ in ()).throw(OSError("export failed"))
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "BACKUP_RECOVERY_INCOMPLETE")
        self.assertTrue(any(call[:1] == ["start"] and call[-1] in ("rustfs", "cid-rustfs") for call in docker.calls))

    def test_dl131_compose_fsync_failure_removes_the_incomplete_file(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        original = os.fsync
        compose = br.rollback_compose_path(self.tmp.name, "tx-run")

        def fail_compose(fd):
            try:
                info = os.fstat(fd)
            except OSError:
                return original(fd)
            if compose.exists() and compose.stat().st_ino == info.st_ino:
                raise OSError("compose fsync failed")
            return original(fd)

        os.fsync = fail_compose
        try:
            with self.assertRaises(OSError):
                br.run_backup(**drivers)
        finally:
            os.fsync = original
        self.assertFalse(compose.exists())
        self.assertFalse(archive.exists())

    def test_dl131_staged_fsync_failure_publishes_nothing(self):
        parent = Path(self.tmp.name)
        staged = parent / "stage.tar.gz"
        destination = parent / "out.tar.gz"
        staged.write_bytes(b"staged-bytes")
        original = br._fsync_path

        def fail_stage(path):
            if Path(path) == staged:
                raise OSError("staged fsync failed")
            return original(path)

        br._fsync_path = fail_stage
        try:
            with self.assertRaises(OSError):
                br.publish_staged_archive(staged, destination)
        finally:
            br._fsync_path = original
        self.assertFalse(destination.exists())
        self.assertEqual(staged.read_bytes(), b"staged-bytes")

    def test_dl131_replaced_container_is_not_stopped_or_restarted(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        drivers["fence_state"] = None
        drivers["services"] = ["mega2", "rustfs"]
        filled = br.complete_site_drivers(drivers)
        docker.containers["mega2"]["Id"] = "cid-replaced"
        docker.containers["mega2"]["State"]["Running"] = False
        docker.containers["mega2"]["State"]["Status"] = "exited"
        filled["archive_path"] = archive
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**{key: filled[key] for key in br.RUN_BACKUP_KEYS if key in filled})
        self.assertIn(caught.exception.code, ("BACKUP_CONTAINER_REPLACED", "ROLLBACK_IMAGE_INSPECT_FAILED"))
        self.assertFalse(any(call[:1] == ["stop"] and call[-1] in ("mega2", "cid-replaced", "cid-mega2") for call in docker.calls))
        self.assertFalse(any(call[:1] == ["start"] and call[-1] in ("mega2", "cid-replaced") for call in docker.calls))
        self.assertFalse(archive.exists())

    def test_dl131_case_distinct_database_keeps_quoted_acl_sql(self):
        self.assertEqual(br._identifier("Sales"), '"Sales"')
        self.assertEqual(br._identifier("sales"), '"sales"')
        self.assertNotEqual(br._identifier("Sales"), br._identifier("sales"))

    def test_dl131_builtin_pg_is_exported_from_a_stopped_isolated_copy(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        (Path(drivers["pgdata"]) / "postmaster.pid").write_text("1\n", encoding="utf-8")
        result = br.run_backup(**drivers)
        self.assertTrue(result["ok"])
        self.assertTrue(archive.is_file())
        stops = [call for call in docker.calls if call[:1] == ["stop"] and call[-1] == "cid-postgres"]
        self.assertEqual(len(stops), 1)
        self.assertTrue(any(call[:1] == ["start"] and call[-1] == "cid-postgres" for call in docker.calls))
        self.assertTrue(any(call[:1] == ["run"] and "-d" in call and "postgres" in call for call in docker.calls))
        self.assertFalse(any(call[:1] == ["exec"] and call[1] == "cid-postgres" for call in docker.calls))
        self.assertTrue(all(
            argv[argv.index("-U") + 1] == "mega2"
            for argv in docker.calls
            if argv[:1] == ["exec"] and "-U" in argv and argv[1] in docker.export_servers
        ))
        with tarfile.open(archive, "r:gz") as packed:
            dump = packed.extractfile("pg/mega2.export").read()
        self.assertIn(b"PostgreSQL database dump", dump)

    def test_dl131_pgdata_that_stays_live_after_the_stop_is_refused(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        (Path(drivers["pgdata"]) / "postmaster.pid").write_text("1\n", encoding="utf-8")
        docker.on_stop = None
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "PGDATA_LIVE")
        self.assertFalse(archive.exists())
        self.assertFalse(any(call[:1] == ["run"] and "-d" in call and "postgres" in call for call in docker.calls))

    def test_dl131_unrelated_pgdata_copy_is_refused(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        other = Path(self.tmp.name) / "other-pgdata"
        other.mkdir()
        (other / "PG_VERSION").write_text("16\n", encoding="utf-8")
        drivers["pgdata"] = other
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "PGDATA_SOURCE_UNPROVABLE")
        self.assertFalse(archive.exists())
        self.assertEqual(docker.tags, {})
        self.assertEqual(pg.executed, [])

    def test_dl131_isolated_cluster_mismatch_is_refused(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        docker.export_cluster = "7999999999999999999"
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "PG_EXPORT_IDENTITY_MISMATCH")
        self.assertFalse(archive.exists())

    def test_dl131_builtin_pg_is_restored_when_the_fence_refuses(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        original = docker.run

        def fail_postgres_stop(argv):
            if argv[:1] == ["stop"] and argv[-1] == "cid-postgres":
                docker.calls.append([str(part) for part in argv])
                return 1, "", "stop failed"
            return original(argv)

        docker.run = fail_postgres_stop
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "PG_SERVER_STOP_FAILED")
        self.assertFalse(archive.exists())
        self.assertTrue(any(
            call[:1] == ["update"] and call[-1] == "cid-postgres" and call[1] == "--restart=unless-stopped"
            for call in docker.calls
        ))
        self.assertTrue(any(call[:1] == ["start"] and call[-1] == "cid-postgres" for call in docker.calls))

    def test_dl131_exporter_connection_failure_mutates_nothing(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        project = FakePg("project", oid=202, bound=False)

        def connect(name):
            if name == "project":
                raise RuntimeError("connection refused")
            return pg if name == "mega2" else project

        drivers["connect"] = connect
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "BACKUP_EXPORTER_UNAVAILABLE")
        self.assertEqual(docker.tags, {})
        self.assertEqual(pg.executed, [])
        self.assertFalse(any(call[:1] == ["stop"] for call in docker.calls))
        self.assertFalse(br.fence_state_path(self.tmp.name).exists())
        self.assertFalse(archive.exists())

    def test_dl131_exporter_capability_probe_refuses_a_foreign_database(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        project = FakePg("project", oid=202, bound=False)
        project.database = "other"
        drivers["connect"] = connect_map(pg, project)
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "BACKUP_EXPORTER_UNAVAILABLE")
        self.assertEqual(docker.tags, {})
        self.assertEqual(pg.executed, [])
        self.assertFalse(any(call[:1] == ["stop"] for call in docker.calls))
        self.assertFalse(archive.exists())

    def test_dl131_service_state_drift_under_lock_is_refused(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        original = docker.run
        seen = {"lock": False}

        def drift(argv):
            result = original(argv)
            if argv and argv[0] == "inspect" and not seen["lock"]:
                return result
            return result

        docker.containers["mega2"]["State"]["Running"] = False
        docker.containers["mega2"]["State"]["Status"] = "exited"
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "BACKUP_SERVICE_STATE_DRIFT")
        self.assertFalse(any(call[:1] == ["stop"] for call in docker.calls))
        self.assertFalse(archive.exists())
        self.assertFalse(br.fence_state_path(self.tmp.name).exists())

    def test_dl131_absent_service_label_resolution_refuses_a_late_writer(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        fence["absent_services"] = ["redis"]
        drivers["fence_state"] = fence
        appeared = container_doc("mega2-redis-1")
        appeared["Config"]["Labels"] = {
            "com.docker.compose.project": "mega2",
            "com.docker.compose.service": "redis",
        }
        docker.containers["mega2-redis-1"] = appeared
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "BACKUP_SERVICE_APPEARED")
        self.assertFalse(archive.exists())

    def test_dl131_fence_fsync_failure_removes_the_created_fence(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        original = br.os.fsync
        calls = {"n": 0}

        def boom(fd):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("fence fsync failed")
            return original(fd)

        br.os.fsync = boom
        try:
            with self.assertRaises(OSError):
                br.run_backup(**drivers)
        finally:
            br.os.fsync = original
        self.assertFalse(br.fence_state_path(self.tmp.name).exists())
        self.assertFalse(archive.exists())

    def test_dl131_lost_tag_ack_records_the_created_tag(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        original = docker.run
        seen = {"tag": 0}

        def lost(argv):
            if argv and argv[0] == "tag":
                seen["tag"] += 1
                original(argv)
                raise br.BackupError("BACKUP_DOCKER_TIMEOUT", "tag acknowledgement lost")
            return original(argv)

        docker.run = lost
        with self.assertRaises(br.BackupError):
            br.run_backup(**drivers)
        self.assertEqual(docker.tags, {})
        self.assertFalse(archive.exists())

    def test_dl131_exdev_collision_keeps_a_foreign_sibling(self):
        parent = Path(self.tmp.name)
        staged = parent / "stage.tar.gz"
        destination = parent / "out.tar.gz"
        staged.write_bytes(b"cross-device")
        sibling = parent / ".out.tar.gz.0000000000000000.publish"
        sibling.write_bytes(b"sentinel")
        original_link = os.link
        original_urandom = os.urandom

        def fake_link(src, dst):
            if Path(dst) == destination and Path(src) == staged:
                raise OSError(errno.EXDEV, "cross-device link")
            return original_link(src, dst)

        os.link = fake_link
        os.urandom = lambda n: b"\x00" * n
        try:
            with self.assertRaises(FileExistsError):
                br.publish_staged_archive(staged, destination)
        finally:
            os.link = original_link
            os.urandom = original_urandom
        self.assertEqual(sibling.read_bytes(), b"sentinel")
        self.assertFalse(destination.exists())

    def test_dl131_dry_run_accepts_a_symlinked_parent(self):
        real = Path(self.tmp.name) / "real-parent"
        real.mkdir()
        link = Path(self.tmp.name) / "link-parent"
        link.symlink_to(real)
        preview = br.preview_backup_destination({"archive": str(link / "out.tar.gz")})
        parent_check = [item for item in preview["checks"] if item["check"] == "parent_is_directory"][0]
        self.assertTrue(parent_check["ok"])

    def test_dl131_public_dispatch_honors_cli_stdout(self):
        from deploy_local.py import app
        out = io.StringIO()
        err = io.StringIO()
        code = app.cli_main(["--non-interactive", "backup", "--dry-run"], stdout=out, stderr=err)
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn("BACKUP_DRY_RUN_PREFLIGHT", out.getvalue())

    def test_dl131_preflight_checks_prepared_transactions_before_stop(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        pg.pending = 1
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_PREPARED_XACTS_PRESENT")
        self.assertFalse(any(call[:1] == ["stop"] for call in docker.calls))
        self.assertFalse(archive.exists())

    def test_dl131_publication_requires_a_hard_link(self):
        parent = Path(self.tmp.name)
        staged = parent / "stage.tar.gz"
        destination = parent / "out.tar.gz"
        staged.write_bytes(b"linked")
        original = os.link

        def refuse(src, dst):
            raise OSError(errno.EPERM, "link refused")

        os.link = refuse
        try:
            with self.assertRaises(OSError):
                br.publish_staged_archive(staged, destination)
        finally:
            os.link = original
        self.assertFalse(destination.exists())
        self.assertEqual(staged.read_bytes(), b"linked")

    def test_dl131_cli_converts_driver_errors_to_json(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)

        def boom(argv):
            raise OSError("docker missing")

        docker.run = boom
        err = io.StringIO()
        code = br.cli([str(archive)], err=err, drivers=drivers)
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "DAEMON_UNREACHABLE")
        self.assertFalse(archive.exists())

    def test_dl131_cli_wraps_an_unclassified_failure_as_backup_failed(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        original = br.run_backup

        def explode(**kwargs):
            raise RuntimeError("driver exploded")

        br.run_backup = explode
        try:
            err = io.StringIO()
            code = br.cli([str(archive)], err=err, drivers=drivers)
        finally:
            br.run_backup = original
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "BACKUP_FAILED")
        self.assertFalse(archive.exists())

    def test_dl131_interrupt_between_tag_and_confirmation_leaves_zero_residue(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        original = docker.run
        seen = {"tag": 0}

        def interrupt(argv):
            if argv and argv[0] == "tag":
                seen["tag"] += 1
                if seen["tag"] == 1:
                    original(argv)
                    raise KeyboardInterrupt()
            return original(argv)

        docker.run = interrupt
        with self.assertRaises(KeyboardInterrupt):
            br.run_backup(**drivers)
        self.assertEqual(docker.tags, {})
        self.assertFalse(br.fence_state_path(self.tmp.name).exists())
        self.assertFalse(br.rollback_compose_path(self.tmp.name, "tx-run").exists())
        self.assertEqual(pg.executed, [])
        self.assertFalse(archive.exists())

    def test_dl131_unresolved_rollback_tag_keeps_the_fence(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        original = docker.run
        state = {"tag": 0}

        def tag_then_daemon_error(argv):
            if argv and argv[0] == "tag":
                state["tag"] += 1
                if state["tag"] == 1:
                    original(argv)
                    return 0, "", ""
            if (
                state["tag"] >= 1
                and argv[:2] == ["image", "inspect"]
                and len(argv) > 2
                and str(argv[2]).startswith("mega2-rollback:")
            ):
                docker.calls.append([str(part) for part in argv])
                return 1, "", "daemon unavailable"
            return original(argv)

        docker.run = tag_then_daemon_error
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "BACKUP_RECOVERY_INCOMPLETE")
        self.assertTrue(br.fence_state_path(self.tmp.name).is_file())
        self.assertEqual(docker.tags, {"mega2-rollback:tx-run-mega2": "sha256:mega2"})
        self.assertFalse(archive.exists())
        self.assertEqual(pg.executed, [])

    def test_dl131_cleanup_reconciles_a_persisted_tag_intent(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        tag = br.rollback_tag_name("tx-run", "mega2")
        docker.tags[tag] = "sha256:mega2"
        state = dict(fence)
        state["tx_id"] = "tx-run"
        state["rollback_tag_intents"] = {"mega2": {"tag": tag, "image_id": "sha256:mega2"}}
        br.acquire_fence(self.tmp.name, state)
        removed = br.cleanup_owned_artifacts(docker, self.tmp.name, state, "tx-run")
        self.assertEqual(removed["rollback_tags"], [tag])
        self.assertTrue(removed["fence_state"])
        self.assertEqual(docker.tags, {})
        self.assertFalse(br.fence_state_path(self.tmp.name).exists())

    def test_dl131_cleanup_refuses_an_unresolved_tag_intent(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        original = docker.run

        def daemon_error(argv):
            if argv[:2] == ["image", "inspect"]:
                docker.calls.append([str(part) for part in argv])
                return 1, "", "daemon unavailable"
            return original(argv)

        docker.run = daemon_error
        tag = br.rollback_tag_name("tx-run", "mega2")
        state = dict(fence)
        state["tx_id"] = "tx-run"
        state["rollback_tag_intents"] = {"mega2": {"tag": tag, "image_id": "sha256:mega2"}}
        br.acquire_fence(self.tmp.name, state)
        with self.assertRaises(br.BackupError) as caught:
            br.cleanup_owned_artifacts(docker, self.tmp.name, state, "tx-run")
        self.assertEqual(caught.exception.code, "BACKUP_RECOVERY_INCOMPLETE")
        self.assertTrue(br.fence_state_path(self.tmp.name).is_file())

    def test_dl131_rollback_tag_pointing_elsewhere_is_not_removed(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        tag = br.rollback_tag_name("tx-run", "mega2")
        docker.tags[tag] = "sha256:foreign"
        with self.assertRaises(br.BackupError) as caught:
            br._remove_rollback_tag(docker, tag, expected_image="sha256:mega2")
        self.assertEqual(caught.exception.code, "ROLLBACK_TAG_OWNERSHIP")
        self.assertEqual(docker.tags[tag], "sha256:foreign")

    def test_dl131_uncertain_lock_state_keeps_its_evidence(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        state = dict(fence)
        state["tx_id"] = "tx-run"
        br.acquire_fence(self.tmp.name, state)
        br.persist_lock_state(self.tmp.name, {"uncertain": True, "apply_order": ["mega2"]}, create=True)
        with self.assertRaises(br.BackupError) as caught:
            br.cleanup_owned_artifacts(docker, self.tmp.name, state, "tx-run", owned_lock=True)
        self.assertEqual(caught.exception.code, "BACKUP_LOCK_STATE_UNCERTAIN")
        self.assertTrue(br.lock_state_path(self.tmp.name).is_file())

    def test_dl131_uncertain_lock_state_blocks_the_outer_recovery(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        br.persist_lock_state(self.tmp.name, {"uncertain": True, "apply_order": ["mega2"]}, create=True)
        outcome = br._recover_run_backup(
            docker, pg, self.tmp.name, fence, "tx-run",
            barrier_started=False, owned_lock=True, published=False,
        )
        self.assertFalse(outcome["pg_ok"])
        self.assertIn("lock outcome is uncertain", outcome["errors"])
        self.assertTrue(br.lock_state_path(self.tmp.name).is_file())

    def test_dl131_authority_recheck_under_the_fence_refuses_a_blocked_state(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        original = br.acquire_fence
        manifest_path = Path(self.tmp.name) / "deployment-manifest.json"

        def block_then_fence(root, document):
            path = original(root, document)
            doc = json.loads(manifest_path.read_text(encoding="utf-8"))
            doc["challenge_state"] = "cutover-frozen"
            manifest_path.write_text(json.dumps(doc), encoding="utf-8")
            return path

        br.acquire_fence = block_then_fence
        try:
            with self.assertRaises(br.BackupError) as caught:
                br.run_backup(**drivers)
        finally:
            br.acquire_fence = original
        self.assertEqual(caught.exception.code, "AUTHORITY_STATE_BLOCKED")
        self.assertEqual(docker.tags, {})
        self.assertEqual(pg.executed, [])
        self.assertFalse(br.fence_state_path(self.tmp.name).exists())
        self.assertFalse(archive.exists())

    def test_dl131_install_lock_is_released_after_the_run(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        result = br.run_backup(**drivers)
        self.assertTrue(result["ok"])
        handle = os.open(str(Path(self.tmp.name) / br.INSTALL_LOCK_NAME), os.O_RDWR)
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except OSError:
            acquired = False
        finally:
            if acquired:
                fcntl.flock(handle, fcntl.LOCK_UN)
            os.close(handle)
        self.assertTrue(acquired)

    def test_dl131_project_lock_is_released_after_the_run(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        result = br.run_backup(**drivers)
        self.assertTrue(result["ok"])
        self.assertEqual(docker.lock_containers, {})
        handle = os.open(str(Path(self.tmp.name) / manifest_mod.PROJECT_LOCK_NAME), os.O_RDWR)
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except OSError:
            acquired = False
        finally:
            if acquired:
                fcntl.flock(handle, fcntl.LOCK_UN)
            os.close(handle)
        self.assertTrue(acquired)

    def test_dl131_held_project_lock_excludes_backup(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        lock = Path(self.tmp.name) / manifest_mod.PROJECT_LOCK_NAME
        lock.write_bytes(b"")
        handle = os.open(str(lock), os.O_RDWR)
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            with self.assertRaises(br.BackupError) as caught:
                br.run_backup(**drivers)
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
            os.close(handle)
        self.assertEqual(caught.exception.code, "BACKUP_PROJECT_LOCK_HELD")
        self.assertEqual(docker.tags, {})
        self.assertEqual(pg.executed, [])
        self.assertFalse(archive.exists())

    def test_dl131_anchor_drift_is_refused_before_any_mutation(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        docker.containers["mega2-auth-mega2"]["HostConfig"]["RestartPolicy"]["Name"] = "no"
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "AUTHORITY_CONFLICT")
        self.assertEqual(docker.tags, {})
        self.assertEqual(pg.executed, [])
        self.assertFalse(br.fence_state_path(self.tmp.name).exists())
        self.assertFalse(archive.exists())

    def test_dl131_residual_docker_rollback_tag_is_refused(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        docker.tags["mega2-rollback/mega2/orphan:tx-gone"] = "sha256:orphan"
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "RESIDUAL_FENCE_STATE")
        self.assertEqual(pg.executed, [])
        self.assertFalse(archive.exists())

    def test_dl131_redis_snapshot_torn_during_the_copy_is_refused(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        source = Path(drivers["redis_dir"])
        original = br.shutil.copyfile
        state = {"n": 0}

        def tear(src, dst, **kwargs):
            state["n"] += 1
            if state["n"] == 1:
                (source / "dump.rdb").write_bytes(b"RDB-CHANGED")
            return original(src, dst, **kwargs)

        br.shutil.copyfile = tear
        try:
            with self.assertRaises(br.BackupError) as caught:
                br.freeze_redis_snapshot(source, Path(self.tmp.name) / "snap")
        finally:
            br.shutil.copyfile = original
        self.assertEqual(caught.exception.code, "REDIS_SNAPSHOT_TORN")

    def test_dl131_archive_readback_catches_a_drifting_member(self):
        original = br._member_record

        def wrong(spec):
            record = original(spec)
            record["sha256"] = "0" * 64
            return record

        br._member_record = wrong
        destination = Path(self.tmp.name) / "readback.tar.gz"
        try:
            with self.assertRaises(br.BackupError) as caught:
                br.write_archive(destination, [{"name": "A", "data": b"A"}])
        finally:
            br._member_record = original
        self.assertEqual(caught.exception.code, "BACKUP_OUTPUT_INCOMPLETE")
        self.assertFalse(destination.exists())

    def test_dl131_pg18_image_and_nested_data_dir_are_resolved(self):
        root = Path(self.tmp.name) / "pg18"
        (root / "18" / "docker").mkdir(parents=True)
        (root / "18" / "docker" / "PG_VERSION").write_text("18\n", encoding="utf-8")
        self.assertEqual(br.resolve_pgdata_dir(root), root / "18" / "docker")
        self.assertEqual(br.default_pg_image(root), "postgres:18.7-alpine3.24")
        flat = Path(self.tmp.name) / "pg16"
        flat.mkdir()
        (flat / "PG_VERSION").write_text("16\n", encoding="utf-8")
        self.assertEqual(br.resolve_pgdata_dir(flat), flat)
        self.assertEqual(br.default_pg_image(flat), "postgres:16")

    def test_dl131_foreign_temporary_export_container_is_refused(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        original = br.pg_server_name
        br.pg_server_name = lambda: "mega2-backup-pg-foreign"
        docker.containers["mega2-backup-pg-foreign"] = {
            "Id": "cid-foreign-export",
            "Name": "/mega2-backup-pg-foreign",
            "Config": {"Labels": {"mega2.backup.owner": "someone-else"}},
            "State": {"Running": True, "Status": "running"},
            "HostConfig": {"RestartPolicy": {"Name": "no"}},
        }
        try:
            with self.assertRaises(br.BackupError) as caught:
                br.run_backup(**drivers)
        finally:
            br.pg_server_name = original
        self.assertEqual(caught.exception.code, "PG_SERVER_FAILED")
        self.assertFalse(archive.exists())
        self.assertTrue(docker.containers["mega2-backup-pg-foreign"]["State"]["Running"])

    def test_dl131_temporary_container_of_another_invocation_is_not_removed(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        docker.containers["mega2-backup-pg-foreign"] = {
            "Id": "cid-foreign-export",
            "Name": "/mega2-backup-pg-foreign",
            "Config": {"Labels": {"mega2.backup.owner": "someone-else"}},
            "State": {"Running": True, "Status": "running"},
            "HostConfig": {"RestartPolicy": {"Name": "no"}},
        }
        with self.assertRaises(br.BackupError) as caught:
            br._stop_pg_server(docker, "mega2-backup-pg-foreign", owner="mine")
        self.assertEqual(caught.exception.code, "EXPORT_TEARDOWN_FAILED")
        self.assertTrue(docker.containers["mega2-backup-pg-foreign"]["State"]["Running"])

    def test_dl131_unresolved_pg_role_is_refused_before_the_stop(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        docker.containers["postgres"]["Config"]["Env"] = ["POSTGRES_DB=mega2"]
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "PG_ROLE_UNRESOLVED")
        self.assertEqual(docker.tags, {})
        self.assertEqual(pg.executed, [])
        self.assertFalse(any(call[:1] == ["stop"] for call in docker.calls))
        self.assertFalse(archive.exists())

    def test_dl131_hard_coded_postgres_role_is_rejected_by_the_cluster(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        with self.assertRaises(br.BackupError) as caught:
            br.isolated_pg_export(
                docker, "postgres:16", Path(self.tmp.name), Path(self.tmp.name) / "sock",
                Path(self.tmp.name) / "out", ["mega2"], user="postgres",
            )
        self.assertEqual(caught.exception.code, "PG_SOCKET_NOT_READY")

    def test_dl131_rustfs_payload_and_metadata_namespaces_are_separate(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        rustfs = Path(drivers["rustfs_dir"])
        (rustfs / "opaque-index.json").write_text("original", encoding="utf-8")
        result = br.run_backup(**drivers)
        self.assertTrue(result["ok"])
        with tarfile.open(archive, "r:gz") as packed:
            names = set(packed.getnames())
            index = json.loads(packed.extractfile("rustfs/metadata/opaque-index.json").read().decode("utf-8"))
            payload = packed.extractfile("rustfs/objects/o000002").read()
        self.assertIn("rustfs/metadata/opaque-index.json", names)
        self.assertIn("rustfs/objects/o000001", names)
        self.assertIn("rustfs/objects/o000002", names)
        self.assertNotIn("rustfs/opaque-index.json", names)
        self.assertEqual(index["o000002"]["key"], "opaque-index.json")
        self.assertEqual(payload, b"original")
        self.assertEqual(
            hashlib.sha256(payload).hexdigest(),
            index["o000002"]["sha256"],
        )

    def test_dl131_rustfs_unsupported_layout_is_refused(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        rustfs = Path(drivers["rustfs_dir"])
        (rustfs / "link").symlink_to(rustfs / "object.bin")
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "RUSTFS_LAYOUT_UNSUPPORTED")
        self.assertFalse(archive.exists())

    def test_dl131_rustfs_object_drift_is_refused(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        rustfs = Path(drivers["rustfs_dir"])
        objects = br._rustfs_objects_from_tree(rustfs)
        objects[0]["sha256"] = "0" * 64
        drivers["rustfs_objects"] = objects
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "RUSTFS_OBJECT_MISMATCH")
        self.assertFalse(archive.exists())

    def test_dl131_authority_artifact_is_routed_through_provenance(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        authority = Path(drivers["bind_root"]) / br.AUTHORITY_ARTIFACT
        authority.write_text('{"anchor": true}\n', encoding="utf-8")
        os.chmod(authority, 0o400)
        result = br.run_backup(**drivers)
        self.assertTrue(result["ok"])
        with tarfile.open(archive, "r:gz") as packed:
            names = set(packed.getnames())
            index = json.loads(packed.extractfile("manifest.json").read().decode("utf-8"))
        self.assertIn("provenance/.mega2-authority.json", names)
        self.assertNotIn("bind/.mega2-authority.json", names)
        entry = [item for item in index["members"] if item["name"] == "provenance/.mega2-authority.json"][0]
        self.assertEqual(entry["classification"], "provenance-only")
        self.assertEqual(entry["mode"], 0o400)

    def test_dl131_authority_artifact_mode_and_duplication_are_refused(self):
        drivers, docker, pg, fence, archive = self.fixture.build(self.tmp.name)
        authority = Path(drivers["bind_root"]) / br.AUTHORITY_ARTIFACT
        authority.write_text('{"anchor": true}\n', encoding="utf-8")
        os.chmod(authority, 0o600)
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "AUTHORITY_ARTIFACT_MODE")
        self.assertFalse(archive.exists())

        second = Path(self.tmp.name) / "second"
        second.mkdir()
        os.chmod(second, 0o700)
        drivers, docker, pg, fence, archive = self.fixture.build(second)
        first = Path(drivers["bind_root"]) / br.AUTHORITY_ARTIFACT
        first.write_text('{"anchor": true}\n', encoding="utf-8")
        os.chmod(first, 0o400)
        other = Path(drivers["mega2_root"]) / br.AUTHORITY_ARTIFACT
        other.write_text('{"anchor": true}\n', encoding="utf-8")
        os.chmod(other, 0o400)
        with self.assertRaises(br.BackupError) as caught:
            br.run_backup(**drivers)
        self.assertEqual(caught.exception.code, "AUTHORITY_ARTIFACT_AMBIGUOUS")
        self.assertFalse(archive.exists())

    def test_dl131_target_server_address_is_rejected(self):
        err = io.StringIO()
        code = br.cli(["--dry-run", "--target-server-address", "1.2.3.4"], err=err)
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "UNKNOWN_ARGUMENT")
        from deploy_local.py import app
        self.assertEqual(
            app._parse_lifecycle(["backup", "--dry-run", "--target-server-address", "1.2.3.4"]),
            (None, ("UNKNOWN_ARGUMENT", "The --target-server-address option is not supported by backup.")),
        )

    def test_dl131_closed_verify_gate_survives_the_shell_precheck(self):
        from deploy_local.py import app
        err = io.StringIO()
        rc = app.precheck_dry_run_parent(
            ["--non-interactive", "backup", "verify", "--dry-run", "/tmp/example.tar.gz"],
            "/private/tmp",
            explicit_dry=True,
            environ={},
            stderr=err,
        )
        self.assertEqual(rc, 78)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "BACKUP_VERIFY_NOT_YET_ENABLED")
        out = io.StringIO()
        err2 = io.StringIO()
        self.assertEqual(app.cli_main(["backup", "verify", "/nonexistent.tar.gz"], stdout=out, stderr=err2), 78)
        self.assertEqual(json.loads(err2.getvalue())["error"]["code"], "BACKUP_VERIFY_NOT_YET_ENABLED")

    def test_dl131_dump_validation_reads_only_the_header(self):
        path = Path(self.tmp.name) / "big.sql"
        body = b"-- PostgreSQL database dump\n" + b"x" * (2 * br.STREAM_CHUNK)
        path.write_bytes(body)
        digest, size = br.validate_pg_dump_file(path, "mega2")
        self.assertEqual(size, len(body))
        self.assertEqual(digest, hashlib.sha256(body).hexdigest())
        empty = Path(self.tmp.name) / "empty.sql"
        empty.write_bytes(b"")
        with self.assertRaises(br.BackupError) as caught:
            br.validate_pg_dump_file(empty, "mega2")
        self.assertEqual(caught.exception.code, "BACKUP_OUTPUT_INCOMPLETE")
        placeholder = Path(self.tmp.name) / "placeholder.sql"
        placeholder.write_bytes(b'{"database": "mega2", "kind": "managed-export"}\n')
        with self.assertRaises(br.BackupError) as caught:
            br.validate_pg_dump_file(placeholder, "mega2")
        self.assertEqual(caught.exception.code, "BACKUP_OUTPUT_INCOMPLETE")

    def test_dl131_default_managed_databases_match_the_shipped_compose(self):
        self.assertEqual(br.DEFAULT_MANAGED_DBS, "mega2,megaui")
        previous = os.environ.get("MEGA_BACKUP_MANAGED_DBS")
        os.environ.pop("MEGA_BACKUP_MANAGED_DBS", None)
        try:
            drivers = br.site_drivers()
        finally:
            if previous is not None:
                os.environ["MEGA_BACKUP_MANAGED_DBS"] = previous
        self.assertEqual(drivers["managed_dbs"], ["mega2", "megaui"])
        self.assertEqual(drivers["apply_order"], ["mega2", "megaui"])

if __name__ == "__main__":
    unittest.main()
