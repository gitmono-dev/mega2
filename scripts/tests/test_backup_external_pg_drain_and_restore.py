"""DL-73: external PG lock, scoped drain and in-place rollback rebuild."""
import json
import os
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import backup_restore as br

ROOT = Path(__file__).resolve().parents[2]
CLOSED = {
    "locked": {"mega2": True},
    "open": [],
    "fields": {"mega2": {"running": False, "status": "exited", "restart_policy": "no"}},
}
DRAIN_SQL = (
    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
    "WHERE datname = ANY(%s) AND pid <> pg_backend_pid() AND usename = ANY(%s)"
)


def container_doc(service, image_id="sha256:aaa", container_name=None):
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
        "State": {"Status": "running", "Running": True},
        "HostConfig": {"RestartPolicy": {"Name": "unless-stopped", "MaximumRetryCount": 0}},
        "rollback_tag": "mega2-rollback/mega2/%s:tx-seed" % service,
        "rendered_compose_sha256": "d" * 64,
    }


from tests.test_backup_fence_and_isolation import external_lock_state, successful_pg


class FakeDocker:
    def __init__(self, containers=None, missing_images=(), replacement_image=None, tags=None):
        self.containers = {}
        for doc in (containers or {}).values() if isinstance(containers, dict) else (containers or []):
            stored = json.loads(json.dumps(doc))
            self.containers[stored["Id"]] = stored
            self.containers[stored["Name"].lstrip("/")] = stored
        self.missing_images = set(missing_images)
        self.replacement_image = replacement_image
        self.tags = dict(tags or {})
        self.calls = []
        self.ps_ids = {}

    def run(self, *args):
        if len(args) == 1 and isinstance(args[0], (list, tuple)):
            args = tuple(args[0])
        argv = [str(part) for part in args]
        self.calls.append(argv)
        command = argv[0]
        if command == "inspect" and len(argv) == 2:
            doc = self.containers.get(argv[1])
            if doc is None:
                return 1, "", "no such container"
            return 0, json.dumps([doc]), ""
        if command == "image" and argv[1] == "inspect":
            ref = argv[2]
            if ref in self.missing_images:
                return 1, "", "no such image"
            if ref in self.tags:
                image_id = self.tags[ref]
                if image_id in self.missing_images:
                    return 1, "", "no such image"
                return 0, json.dumps([{"Id": image_id}]), ""
            if ref.startswith("sha256:"):
                return 0, json.dumps([{"Id": ref}]), ""
            return 1, "", "no such image"
        if command == "tag":
            self.tags[argv[2]] = argv[1]
            return 0, "", ""
        if command == "compose" and "up" in argv:
            service = argv[-1]
            image = self.replacement_image or self._recorded(service)
            created = "recreated-%s" % service
            doc = {
                "Id": created,
                "Image": image,
                "Name": "/" + created,
                "State": {"Status": "running", "Running": True},
                "HostConfig": {},
                "Config": {"Labels": {br.COMPOSE_SERVICE_LABEL: service}},
            }
            self.containers[created] = doc
            self.ps_ids[service] = created
            return 0, "", "Container %s Started" % created
        if command == "compose" and "ps" in argv:
            service = argv[-1]
            created = self.ps_ids.get(service)
            if not created:
                return 0, "", ""
            return 0, created + "\n", ""
        if command in ("compose", "volume", "rm", "update", "stop", "start"):
            return 0, "", ""
        return 1, "", "unsupported command: %s" % command

    def _recorded(self, service):
        for doc in self.containers.values():
            labels = ((doc.get("Config") or {}).get("Labels") or {})
            if labels.get(br.COMPOSE_SERVICE_LABEL) == service:
                return doc.get("Image")
        return None


class FakePg:
    def __init__(self, preimages=None, fail_execute_at=None, fail_with=RuntimeError, sessions=None, backend_pid=99):
        self.preimages = dict(preimages or {})
        self.fail_execute_at = fail_execute_at
        self.fail_with = fail_with
        self.sessions = list(sessions or [])
        self.backend_pid = backend_pid
        self.log = []
        self.executed = []
        self.locked = set()
        self.writes = []
        self.terminated = []

    def query(self, sql, params=()):
        self.log.append(("query", sql, tuple(params)))
        if "FROM pg_database WHERE datname = %s" in sql:
            database = params[0]
            if database not in self.preimages:
                return []
            value = self.preimages[database]
            if value == "MISSING":
                return [{"datname": database}]
            return [{"datname": database, "datacl": value}]
        if "pg_terminate_backend" in sql:
            managed_dbs = set(params[0]) if params else set()
            managed_roles = set(params[1]) if len(params) > 1 else set()
            rows = []
            for session in self.sessions:
                if "datname = ANY(%s)" in sql and session["datname"] not in managed_dbs:
                    continue
                if "usename = ANY(%s)" in sql and session["usename"] not in managed_roles:
                    continue
                if "pid <> pg_backend_pid()" in sql and session["pid"] == self.backend_pid:
                    continue
                if " IN (" in sql:
                    continue
                self.terminated.append(session["pid"])
                rows.append({"pg_terminate_backend": session.get("flag", True)})
            if not self.sessions and not rows:
                return [{"pg_terminate_backend": True}]
            return rows
        return []

    def execute(self, sql, params=()):
        self.log.append(("execute", sql, tuple(params)))
        executed_count = sum(1 for kind, _sql, _params in self.log if kind == "execute")
        if self.fail_execute_at is not None and executed_count == self.fail_execute_at:
            self.fail_execute_at = None
            raise self.fail_with("permission denied")
        self.executed.append(sql)
        if sql.startswith("REVOKE CONNECT"):
            self.locked.add(sql.split("DATABASE ", 1)[1].split(" FROM", 1)[0].strip('"'))
        if sql.startswith("GRANT CONNECT"):
            self.locked.discard(sql.split("DATABASE ", 1)[1].split(" TO", 1)[0].strip('"'))
        return 1

    def connect_and_write(self, name):
        if name in self.locked:
            return False
        if name not in self.preimages and name != "project_b":
            return False
        self.writes.append(name)
        return True


class QueryOnlyPg:
    def query(self, sql, params=()):
        return [{"datname": "project_b"}]


def lock_state(pg, databases=("project", "mega2"), apply_order=("project", "mega2"), roles=("mega2_app",)):
    return br.lock_external_pg(pg, list(databases), list(roles), list(apply_order), maintenance_db="postgres")


def complete_state(order, acl, roles=("mega2_app",), maintenance="postgres"):
    state = external_lock_state(databases=tuple(order), roles=roles)
    state["orig_managed_db_acl"] = dict(acl)
    state["roles"] = list(roles)
    state["maintenance_db"] = maintenance
    return state


class ExternalPgLockTests(unittest.TestCase):
    def test_dl73_lock_revokes_public_and_managed_roles_in_apply_order(self):
        pg = FakePg(preimages={
            "project": ["mega2_app=c/owner"],
            "mega2": ["mega2_app=c/owner"],
            "views": None,
        })
        state = lock_state(pg, databases=("views", "project", "mega2"), apply_order=("views", "project", "mega2"))
        self.assertEqual(state["apply_order"], ["views", "project", "mega2"])
        self.assertEqual(pg.executed, [
            'REVOKE CONNECT ON DATABASE "views" FROM PUBLIC, "mega2_app"',
            'REVOKE CONNECT ON DATABASE "project" FROM PUBLIC, "mega2_app"',
            'REVOKE CONNECT ON DATABASE "mega2" FROM PUBLIC, "mega2_app"',
        ])
        self.assertEqual(state["orig_managed_db_acl"]["project"], ["mega2_app=c/owner"])
        self.assertEqual(state["roles"], ["mega2_app"])
        self.assertTrue(state["orig_role_connlimits"])
        self.assertTrue(state["orig_schema_table_acl"]["project"])
        self.assertFalse(br.statements_touch_database(state["statements"], "postgres"))

    def test_dl73_mixed_case_identifier_is_quoted(self):
        pg = FakePg(preimages={"Mega2": ["mega2_app=c/owner"]})
        state = br.lock_external_pg(pg, ["Mega2"], ["mega2_app"], ["Mega2"], maintenance_db="postgres")
        self.assertEqual(pg.executed, ['REVOKE CONNECT ON DATABASE "Mega2" FROM PUBLIC, "mega2_app"'])
        self.assertEqual(state["orig_managed_db_acl"]["Mega2"], ["mega2_app=c/owner"])

    def test_dl73_quote_and_backslash_identifiers_are_refused(self):
        pg = FakePg(preimages={"mega2": None})
        for bad in ('me"ga2', "me\\ga2", "me\nga2"):
            with self.assertRaises(br.BackupError) as caught:
                br.quote_pg_ident(bad)
            self.assertEqual(caught.exception.code, "UNSAFE_IDENTIFIER")
        self.assertEqual(pg.executed, [])

    def test_dl73_case_collision_is_refused_before_mutation(self):
        pg = FakePg(preimages={"Postgres": None, "postgres": None})
        with self.assertRaises(br.BackupError) as caught:
            br.lock_external_pg(pg, ["Postgres", "postgres"], ["mega2_app"], ["Postgres", "postgres"])
        self.assertEqual(caught.exception.code, "UNSAFE_IDENTIFIER")
        self.assertEqual(pg.executed, [])

    def test_dl73_role_iterator_is_not_consumed_before_revoke(self):
        pg = FakePg(preimages={"mega2": ["mega2_app=c/owner"]})
        state = br.lock_external_pg(pg, ["mega2"], iter(["mega2_app"]), ["mega2"], maintenance_db="postgres")
        self.assertEqual(state["roles"], ["mega2_app"])
        self.assertEqual(pg.executed, ['REVOKE CONNECT ON DATABASE "mega2" FROM PUBLIC, "mega2_app"'])

    def test_dl73_second_lock_failure_compensates_in_reverse(self):
        pg = FakePg(
            preimages={"alpha": None, "beta": None, "gamma": None},
            fail_execute_at=3,
        )
        with self.assertRaises(br.BackupError) as caught:
            lock_state(pg, databases=("alpha", "beta", "gamma"), apply_order=("alpha", "beta", "gamma"))
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_LOCK_PARTIAL")
        grants = [sql for sql in pg.executed if sql.startswith("GRANT CONNECT")]
        self.assertEqual(grants[0], 'GRANT CONNECT ON DATABASE "beta" TO PUBLIC')
        self.assertEqual(grants[1], 'GRANT CONNECT ON DATABASE "alpha" TO PUBLIC')

    def test_dl73_backup_error_also_compensates(self):
        pg = FakePg(preimages={"project": None, "mega2": None}, fail_execute_at=2, fail_with=br.BackupError)
        with self.assertRaises(br.BackupError) as caught:
            lock_state(pg)
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_LOCK_PARTIAL")
        self.assertIn('GRANT CONNECT ON DATABASE "project" TO PUBLIC', pg.executed)
        self.assertEqual(caught.exception.state["applied"], ["project"])

    def test_dl73_compensation_continues_after_one_grant_fails(self):
        pg = FakePg(preimages={"alpha": None, "beta": None, "gamma": None}, fail_execute_at=3)
        real = pg.execute
        seen = {"grants": 0}

        def fail_first_grant(sql, params=()):
            if sql.startswith("GRANT CONNECT"):
                seen["grants"] += 1
                if seen["grants"] == 1:
                    pg.executed.append(sql)
                    raise RuntimeError("grant failed")
            return real(sql, params)

        pg.execute = fail_first_grant
        with self.assertRaises(br.BackupError) as caught:
            lock_state(pg, databases=("alpha", "beta", "gamma"), apply_order=("alpha", "beta", "gamma"))
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_LOCK_PARTIAL")
        self.assertIn('GRANT CONNECT ON DATABASE "alpha" TO PUBLIC', pg.executed)
        self.assertTrue(caught.exception.state["compensation_errors"])

    def test_dl73_preimage_can_be_persisted_before_the_first_revoke(self):
        pg = FakePg(preimages={"mega2": ["mega2_app=c/owner"]})
        preimage = br.capture_pg_lock_preimage(
            pg, ["mega2"], ["mega2"], managed_roles=["mega2_app"], maintenance_db="postgres"
        )
        self.assertEqual(pg.executed, [])
        self.assertEqual(preimage["orig_managed_db_settings"]["mega2"], [])
        self.assertTrue(preimage["orig_schema_table_acl"]["mega2"])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "preimage.json"
            path.write_text(json.dumps(preimage), encoding="utf-8")
            stored = json.loads(path.read_text(encoding="utf-8"))
        state = br.lock_external_pg(
            pg, ["mega2"], ["mega2_app"], ["mega2"], maintenance_db="postgres", preimage=stored
        )
        self.assertTrue(state["revoked"])
        self.assertEqual(pg.executed[0], 'REVOKE CONNECT ON DATABASE "mega2" FROM PUBLIC, "mega2_app"')

    def test_dl73_missing_canonical_state_does_not_revoke(self):
        pg = FakePg()
        with self.assertRaises(br.BackupError) as caught:
            br.restore_external_pg_lock_state(pg, {"apply_order": ["mega2"]})
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_LOCK_STATE_INCOMPLETE")
        self.assertEqual(pg.executed, [])

    def test_dl73_full_preimage_restores_settings_limits_and_keeps_object_acl(self):
        pg = FakePg(preimages={"mega2": None})
        state = lock_state(pg, databases=("mega2",), apply_order=("mega2",))
        state["orig_managed_db_settings"]["mega2"] = [
            {"role": "mega2_app", "settings": ["work_mem=4MB"], "setdatabase": 0},
            {"role": "mega2_app", "settings": ["work_mem=8MB"], "setdatabase": 16384},
            {"role": "unrelated_app", "settings": ["work_mem=16MB"], "setdatabase": 16384},
            {"role": "ALL", "settings": ["statement_timeout=5s"], "setdatabase": 16384},
        ]
        state["acl_only"] = False
        state["orig_role_connlimits"] = {"mega2_app": 4, "admin": 10}
        state["orig_schema_table_acl"]["mega2"] = [{
            "datname": "mega2",
            "schema_name": "public",
            "table_name": None,
            "kind": None,
            "schema_acl": ["admin=U/admin"],
            "table_acl": None,
        }]
        pg.executed.clear()
        restored = br.restore_external_pg_lock_state(pg, state)
        self.assertIn('GRANT CONNECT ON DATABASE "mega2" TO PUBLIC', pg.executed)
        self.assertIn('ALTER ROLE "mega2_app" IN DATABASE "mega2" SET "work_mem" TO \'8MB\'', pg.executed)
        # Role-level rows and other projects' roles are cluster state the lock never changed.
        self.assertFalse([sql for sql in pg.executed if "4MB" in sql or "unrelated_app" in sql])
        self.assertIn('ALTER ROLE ALL IN DATABASE "mega2" SET "statement_timeout" TO \'5s\'', pg.executed)
        # PostgreSQL 16 refuses this statement for the control role itself.
        self.assertFalse([sql for sql in pg.executed if "CONNECTION LIMIT" in sql])
        self.assertEqual(restored["schema_table_acl"]["mega2"][0]["schema_acl"], ["admin=U/admin"])
        broken = json.loads(json.dumps(state))
        broken.pop("roles")
        pg.executed.clear()
        with self.assertRaises(br.BackupError) as caught:
            br.restore_external_pg_lock_state(pg, broken)
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_LOCK_STATE_INCOMPLETE")
        self.assertEqual(pg.executed, [])

    def test_dl73_restore_follows_reverse_apply_order_and_returns_role_grant(self):
        pg = FakePg(preimages={"project": ["mega2_app=c/owner"], "mega2": None})
        state = lock_state(pg, apply_order=("project", "mega2"))
        pg.executed.clear()
        restored = br.restore_external_pg_lock_state(pg, state)
        grants = [item["db"] for item in restored["restored"]]
        self.assertEqual(grants[0], "mega2")
        self.assertIn("project", grants)
        self.assertLess(grants.index("mega2"), grants.index("project"))
        self.assertIn('GRANT CONNECT ON DATABASE "project" TO "mega2_app"', pg.executed)
        self.assertEqual(pg.executed[0], 'GRANT CONNECT ON DATABASE "mega2" TO PUBLIC')
        self.assertFalse(br.statements_touch_database(restored["statements"], "postgres"))

    def test_dl73_quoted_role_and_grant_option_are_restored(self):
        pg = FakePg(preimages={"mega2": ['"Mega2App"=c*/owner', "=T/owner"]})
        state = br.lock_external_pg(pg, ["mega2"], ["Mega2App"], ["mega2"], maintenance_db="postgres")
        pg.executed.clear()
        br.restore_external_pg_lock_state(pg, state)
        self.assertIn('GRANT CONNECT ON DATABASE "mega2" TO "Mega2App" WITH GRANT OPTION', pg.executed)
        self.assertNotIn('GRANT CONNECT ON DATABASE "mega2" TO PUBLIC', pg.executed)

    def test_dl73_datacl_text_is_decoded_and_missing_datacl_is_refused(self):
        # psycopg returns `aclitem[]` as array text.
        text = FakePg(preimages={"mega2": '{"mega2_app=c/owner",=Tc/owner}'})
        state = br.lock_external_pg(text, ["mega2"], ["mega2_app"], ["mega2"], maintenance_db="postgres")
        self.assertEqual(state["orig_managed_db_acl"]["mega2"], ["mega2_app=c/owner", "=Tc/owner"])
        malformed = FakePg(preimages={"mega2": "mega2_app=c/owner"})
        with self.assertRaises(br.BackupError) as caught:
            br.lock_external_pg(malformed, ["mega2"], ["mega2_app"], ["mega2"], maintenance_db="postgres")
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_LOCK_STATE_INCOMPLETE")
        self.assertEqual(malformed.executed, [])
        missing = FakePg(preimages={"mega2": "MISSING"})
        with self.assertRaises(br.BackupError) as caught:
            br.lock_external_pg(missing, ["mega2"], ["mega2_app"], ["mega2"], maintenance_db="postgres")
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_LOCK_STATE_INCOMPLETE")
        self.assertEqual(missing.executed, [])

    def test_dl73_null_default_acl_is_regranted(self):
        pg = FakePg(preimages={"mega2": None})
        state = lock_state(pg, databases=("mega2",), apply_order=("mega2",))
        pg.executed.clear()
        br.restore_external_pg_lock_state(pg, state)
        self.assertIn('GRANT CONNECT ON DATABASE "mega2" TO PUBLIC', pg.executed)
        self.assertFalse(br.statements_touch_database(pg.executed, "postgres"))

    def test_dl73_restore_refuses_maintenance_before_any_sql(self):
        pg = FakePg()
        state = complete_state(
            ["project", "postgres"],
            {"project": None, "postgres": None},
        )
        with self.assertRaises(br.BackupError) as caught:
            br.restore_external_pg_lock_state(pg, state)
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_MAINTENANCE_SCOPE")
        self.assertEqual(pg.executed, [])
        self.assertFalse(br.statements_touch_database(pg.executed, "postgres"))

    def test_dl73_capture_refuses_the_maintenance_database(self):
        pg = FakePg(preimages={"postgres": None})
        with self.assertRaises(br.BackupError) as caught:
            br.capture_pg_lock_preimage(
                pg, ["postgres"], ["postgres"], managed_roles=["mega2_app"], maintenance_db="postgres"
            )
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_MAINTENANCE_SCOPE")
        self.assertEqual(pg.executed, [])

    def test_dl73_drain_requires_a_closed_barrier_and_true_results(self):
        pg = FakePg()
        with self.assertRaises(br.BackupError) as caught:
            br.drain_external_pg_sessions(pg, ["mega2"], ["mega2_app"], barrier={"locked": {}, "open": ["mega2"]})
        self.assertEqual(caught.exception.code, "BACKUP_BARRIER_OPEN")
        self.assertEqual(pg.log, [])
        opened = FakePg()
        with self.assertRaises(br.BackupError) as caught:
            br.drain_external_pg_sessions(
                opened, ["mega2"], ["mega2_app"],
                barrier={"locked": {"mega2": "false"}, "open": [], "fields": CLOSED["fields"]},
            )
        self.assertEqual(caught.exception.code, "BACKUP_BARRIER_OPEN")
        self.assertEqual(opened.log, [])
        bare = FakePg()
        with self.assertRaises(br.BackupError) as caught:
            br.drain_external_pg_sessions(bare, ["mega2"], ["mega2_app"], barrier={"locked": {"mega2": True}, "open": []})
        self.assertEqual(caught.exception.code, "BACKUP_BARRIER_OPEN")
        bad = FakePg(sessions=[{"pid": 7, "datname": "mega2", "usename": "mega2_app", "flag": False}])
        with self.assertRaises(br.BackupError) as caught:
            br.drain_external_pg_sessions(bad, ["mega2"], ["mega2_app"], barrier=CLOSED, maintenance_db="postgres")
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_DRAIN_INCOMPLETE")
        null = FakePg(sessions=[{"pid": 7, "datname": "mega2", "usename": "mega2_app", "flag": None}])
        with self.assertRaises(br.BackupError) as caught:
            br.drain_external_pg_sessions(null, ["mega2"], ["mega2_app"], barrier=CLOSED, maintenance_db="postgres")
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_DRAIN_INCOMPLETE")
        sessions = [
            {"pid": 11, "datname": "mega2", "usename": "mega2_app"},
            {"pid": 12, "datname": "project_b", "usename": "mega2_app"},
            {"pid": 13, "datname": "mega2", "usename": "observer"},
            {"pid": 99, "datname": "mega2", "usename": "mega2_app"},
        ]
        live = FakePg(sessions=sessions, backend_pid=99)
        ok = br.drain_external_pg_sessions(
            live, iter(["mega2"]), iter(["mega2_app"]), barrier=CLOSED, maintenance_db="postgres"
        )
        self.assertEqual(br.DRAIN_SQL, DRAIN_SQL)
        self.assertNotIn(" IN (", br.DRAIN_SQL)
        self.assertEqual(live.log[-1], ("query", DRAIN_SQL, (["mega2"], ["mega2_app"])))
        self.assertEqual(live.terminated, [11])
        self.assertEqual(ok["count"], 1)
        self.assertNotIn(12, live.terminated)
        self.assertNotIn(13, live.terminated)
        self.assertNotIn(99, live.terminated)

    def test_dl73_maintenance_database_is_refused(self):
        pg = FakePg(preimages={"postgres": None})
        with self.assertRaises(br.BackupError) as caught:
            br.drain_external_pg_sessions(pg, ["postgres"], ["mega2_app"], barrier=CLOSED, maintenance_db="postgres")
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_MAINTENANCE_SCOPE")
        self.assertEqual(pg.log, [])

    def test_dl73_database_b_stays_writable_through_the_lock(self):
        pg = FakePg(preimages={"mega2": ["mega2_app=c/owner"], "project_b": None})
        self.assertTrue(br.unrelated_database_probe(pg, "project_b"))
        state = lock_state(pg, databases=("mega2",), apply_order=("mega2",))
        br.drain_external_pg_sessions(pg, ["mega2"], ["mega2_app"], barrier=CLOSED, maintenance_db="postgres")
        self.assertTrue(br.unrelated_database_probe(pg, "project_b"))
        self.assertFalse(br.statements_touch_database(state["statements"], "project_b"))
        restored = br.restore_external_pg_lock_state(pg, state)
        self.assertFalse(br.statements_touch_database(restored["statements"], "postgres"))
        self.assertTrue(br.unrelated_database_probe(pg, "project_b"))
        self.assertGreaterEqual(pg.writes.count("project_b"), 3)
        self.assertFalse(br.unrelated_database_probe(QueryOnlyPg(), "project_b"))
        blocked = FakePg(preimages={"mega2": None})
        blocked.locked.add("project_b")
        self.assertFalse(blocked.connect_and_write("project_b"))

    def _rebuild_fixture(self, tmp, tx_id, containers, project="mega2"):
        fence = br.fence_state_document(
            tx_id,
            containers,
            external_lock_state(databases=("project",)),
            created_at="2026-12-26T00:00:00Z",
        )
        docker = FakeDocker(containers={doc["Name"].lstrip("/"): doc for doc in containers})
        br.tag_existing_containers(docker, fence, tx_id, project)
        br.write_rollback_compose(tmp, fence, tx_id, project)
        live = Path(tmp) / "live-compose.yml"
        live.write_text(
            "services:\n  mega2:\n    image: mega2:local\n    volumes:\n      - mega2-data:/data\n",
            encoding="utf-8",
        )
        overlay = Path(tmp) / "overlay.yml"
        overlay.write_text("services: {}\n", encoding="utf-8")
        return fence, docker, live, overlay

    def test_dl73_rebuild_checks_images_before_up_and_inspects_the_new_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o700)
            containers = [
                container_doc("mega2", "sha256:mega2", container_name="mega2-mega2-1"),
                container_doc("rustfs", "sha256:rustfs", container_name="mega2-rustfs"),
            ]
            fence, docker, live, overlay = self._rebuild_fixture(tmp, "tx-rb", containers)
            result = br.rebuild_from_rollback_compose(
                docker, tmp, fence, "tx-rb", project="mega2", live_compose=live, overlays=[overlay]
            )
            self.assertEqual(result["rebuilt"], ["mega2", "rustfs"])
            ups = [call for call in docker.calls if call[0] == "compose" and "up" in call]
            self.assertEqual(len(ups), 2)
            for call in ups:
                self.assertEqual(call[1:3], ["-p", "mega2"])
                self.assertEqual(call[3:5], ["-f", str(live)])
                self.assertEqual(call[5:7], ["-f", str(overlay)])
                self.assertEqual(call[7:9], ["-f", str(Path(tmp) / "rollback-compose-tx-rb.yml")])
                self.assertIn("--force-recreate", call)
            self.assertTrue(any(call[0] == "compose" and "ps" in call and "-q" in call for call in docker.calls))
            self.assertIn(["inspect", "recreated-mega2"], docker.calls)
            tag_at = docker.calls.index(["image", "inspect", "mega2-rollback/mega2/mega2:tx-rb"])
            self.assertLess(tag_at, docker.calls.index(ups[0]))
            self.assertEqual(fence["services"]["mega2"]["service"], "mega2")
            self.assertNotEqual(fence["services"]["mega2"]["cid"], "cid-mega2")

    def test_dl73_rebuild_refuses_an_empty_compose_before_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o700)
            containers = [container_doc("mega2", "sha256:mega2")]
            fence = br.fence_state_document(
                "tx-empty", containers, external_lock_state(), created_at="2026-12-26T00:00:00Z"
            )
            path = Path(tmp) / "rollback-compose-tx-empty.yml"
            path.write_text("services: {}\n", encoding="utf-8")
            os.chmod(path, 0o600)
            live = Path(tmp) / "live-compose.yml"
            live.write_text("services: {}\n", encoding="utf-8")
            docker = FakeDocker(containers={"mega2": containers[0]})
            with self.assertRaises(br.BackupError) as caught:
                br.rebuild_from_rollback_compose(docker, tmp, fence, "tx-empty", live_compose=live)
            self.assertEqual(caught.exception.code, "ROLLBACK_COMPOSE_DRIFT")
            self.assertFalse(any(call[0] == "compose" for call in docker.calls))

    def test_dl73_rebuild_refuses_pull_policy_or_service_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o700)
            containers = [container_doc("mega2", "sha256:mega2")]
            fence, docker, live, _overlay = self._rebuild_fixture(tmp, "tx-pull", containers)
            path = Path(tmp) / "rollback-compose-tx-pull.yml"
            path.write_text(
                "services:\n  mega2:\n    image: mega2-rollback/mega2/mega2:tx-pull\n    pull_policy: always\n",
                encoding="utf-8",
            )
            with self.assertRaises(br.BackupError) as caught:
                br.rebuild_from_rollback_compose(docker, tmp, fence, "tx-pull", live_compose=live)
            self.assertEqual(caught.exception.code, "ROLLBACK_COMPOSE_DRIFT")
            path.write_text(
                "services:\n  mega2:\n    image: mega2-rollback/mega2/mega2:tx-pull\n    pull_policy: never\n"
                "  extra:\n    image: mega2-rollback/mega2/extra:tx-pull\n    pull_policy: never\n",
                encoding="utf-8",
            )
            with self.assertRaises(br.BackupError) as caught:
                br.rebuild_from_rollback_compose(docker, tmp, fence, "tx-pull", live_compose=live)
            self.assertEqual(caught.exception.code, "ROLLBACK_COMPOSE_DRIFT")
            path.write_text(
                "services:\n  other:\n    image: mega2-rollback/mega2/other:tx-pull\n    pull_policy: never\n",
                encoding="utf-8",
            )
            with self.assertRaises(br.BackupError) as caught:
                br.rebuild_from_rollback_compose(docker, tmp, fence, "tx-pull", live_compose=live)
            self.assertEqual(caught.exception.code, "ROLLBACK_COMPOSE_DRIFT")
            self.assertFalse(any(call[0] == "compose" and "up" in call for call in docker.calls))

    def test_dl73_rebuild_reports_image_drift_on_the_recreated_container(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o700)
            containers = [container_doc("mega2", "sha256:mega2")]
            fence, docker, live, _overlay = self._rebuild_fixture(tmp, "tx-bad", containers)
            docker.replacement_image = "sha256:other"
            with self.assertRaises(br.BackupError) as caught:
                br.rebuild_from_rollback_compose(docker, tmp, fence, "tx-bad", live_compose=live)
            self.assertEqual(caught.exception.code, "BACKUP_IMAGE_DRIFT")

    def test_dl73_rebuild_reports_rollback_image_missing_before_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o700)
            containers = [container_doc("mega2", "sha256:mega2")]
            fence, docker, live, _overlay = self._rebuild_fixture(tmp, "tx-miss", containers)
            docker.missing_images.add("sha256:mega2")
            with self.assertRaises(br.BackupError) as caught:
                br.rebuild_from_rollback_compose(docker, tmp, fence, "tx-miss", live_compose=live)
            self.assertEqual(caught.exception.code, "ROLLBACK_IMAGE_MISSING")
            self.assertFalse(any(call[0] == "compose" for call in docker.calls))

    def test_dl73_rebuild_refuses_a_missing_rollback_tag_before_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o700)
            containers = [container_doc("mega2", "sha256:mega2")]
            fence, docker, live, _overlay = self._rebuild_fixture(tmp, "tx-tag", containers)
            docker.tags.pop("mega2-rollback/mega2/mega2:tx-tag")
            with self.assertRaises(br.BackupError) as caught:
                br.rebuild_from_rollback_compose(docker, tmp, fence, "tx-tag", live_compose=live)
            self.assertEqual(caught.exception.code, "ROLLBACK_IMAGE_MISSING")
            self.assertFalse(any(call[0] == "compose" and "up" in call for call in docker.calls))

    def test_dl73_rebuild_refuses_an_ambiguous_compose_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o700)
            containers = [container_doc("mega2", "sha256:mega2")]
            fence, docker, live, _overlay = self._rebuild_fixture(tmp, "tx-amb", containers)
            real = docker.run

            def two_ids(*args):
                argv = [str(part) for part in args]
                if argv and argv[0] == "compose" and "ps" in argv:
                    docker.calls.append(argv)
                    return 0, "recreated-a\nrecreated-b\n", ""
                return real(*args)

            docker.run = two_ids
            with self.assertRaises(br.BackupError) as caught:
                br.rebuild_from_rollback_compose(docker, tmp, fence, "tx-amb", live_compose=live)
            self.assertEqual(caught.exception.code, "ROLLBACK_REBUILD_FAILED")

    def test_dl73_shell_helper_prints_the_rollback_path_and_layered_files(self):
        script = ROOT / "scripts" / "deploy_local" / "sh_40_ops.sh"
        proc = subprocess.run(
            ["bash", "-c", 'source "$1"; dl_backup_rollback_compose "$2" "$3"', "bash", str(script), "/auth", "tx1"],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "/auth/rollback-compose-tx1.yml")
        layered = subprocess.run(
            [
                "bash", "-c",
                'source "$1"; dl_backup_rollback_up_argv "$2" "$3" "$4" "$5"',
                "bash", str(script), "mega2", "/live.yml", "/auth/rollback-compose-tx1.yml", "/overlay.yml",
            ],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(layered.returncode, 0, layered.stderr)
        self.assertEqual(
            layered.stdout.splitlines(),
            ["compose", "-p", "mega2", "-f", "/live.yml", "-f", "/overlay.yml", "-f", "/auth/rollback-compose-tx1.yml"],
        )
        self.assertEqual(stat.S_IMODE(script.stat().st_mode) & 0o111, 0)


class ShippedCatalogSqlTests(unittest.TestCase):
    def test_dl131_identity_sql_names_the_real_objects_and_one_database(self):
        for name in ("mst2_metadata_family_identity", "mst2_metadata_identity_immutable", "mst2_metadata_namespace"):
            self.assertIn(name, br.PHYSICAL_IDENTITY_SQL)
        self.assertNotIn("storage_route_metadata_family", br.PHYSICAL_IDENTITY_SQL)
        self.assertIn("current_database()", br.PHYSICAL_IDENTITY_SQL)
        self.assertEqual(br.SQL_CATALOG_ORACLE_TRIGGER, "mst2_metadata_identity_immutable")

    def test_dl131_site_driver_reads_each_database_on_its_own_connection(self):
        opened = []

        class Cursor:
            description = [("datname",)]

            def execute(self, sql, params):
                self.sql, self.params = sql, params

            def fetchall(self):
                return [(opened[-1],)]

        class Connection:
            def cursor(self):
                return Cursor()

            def close(self):
                opened.append("closed")

        module = types.ModuleType("psycopg")

        def connect(dsn):
            opened.append(dsn.rsplit("/", 1)[1])
            return Connection()

        module.connect = connect
        with mock.patch.dict(sys.modules, {"psycopg": module}):
            pg = br._DsnPg("postgres://u@h/postgres")
            rows = [pg.read(name, br.PHYSICAL_IDENTITY_SQL, (name,))[0]["datname"] for name in ("mega2", "views")]
            Cursor.description = None
            self.assertEqual(pg.read("mega2", "SET x TO 1", ()), [])
        self.assertEqual(rows, ["mega2", "views"])
        self.assertEqual(opened, ["mega2", "closed", "views", "closed", "mega2", "closed"])

    def test_dl131_every_preflight_query_binds_its_own_parameters(self):
        pg = successful_pg()
        checked = []
        original_query, original_read = pg.query, pg.read

        def query(sql, params=()):
            checked.append(br.bind_pg_params(sql, params))
            return original_query(sql, params)

        def read(database, sql, params=()):
            checked.append(br.bind_pg_params(sql, params))
            return original_read(database, sql, params)

        pg.query, pg.read = query, read
        report = br.external_pg_preflight(pg, ["project"], ["mega2_app"], "postgres")
        self.assertTrue(report["ok"], report)
        self.assertTrue(any("pg_stat_activity" in sql and "'mega2_app'" in sql for sql in checked))


if __name__ == "__main__":
    unittest.main()
