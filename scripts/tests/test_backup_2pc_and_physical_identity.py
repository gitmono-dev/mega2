"""DL-105: 2PC drain/tail rechecks, PG physical identity and failure recovery."""
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import backup_restore as br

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
            ["GRANT CONNECT ON DATABASE project TO PUBLIC", "GRANT CONNECT ON DATABASE mega2 TO PUBLIC"],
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
            ["GRANT CONNECT ON DATABASE project TO PUBLIC", "GRANT CONNECT ON DATABASE mega2 TO PUBLIC"],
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
        self.assertIn("GRANT CONNECT ON DATABASE mega2 TO PUBLIC", self.pg.executed)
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
                ["GRANT CONNECT ON DATABASE project TO PUBLIC", "GRANT CONNECT ON DATABASE mega2 TO PUBLIC"],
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


if __name__ == "__main__":
    unittest.main()
