"""DL-107 and DL-138: compose, image, PostgreSQL prechecks, and the ACL preimage."""
import ast
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import pg_precheck
from deploy_local.py import updater


def _isolated_update(argv):
    # HOME, the preview parent (TMPDIR) and the deployment directory are
    # sibling private directories: the installer refuses a preview parent that
    # sits inside the real deployment directory (INSECURE_PREVIEW).
    with tempfile.TemporaryDirectory() as raw:
        sandbox = Path(raw).resolve()
        os.chmod(sandbox, 0o700)
        home, tmp, deploy = sandbox / "home", sandbox / "tmp", sandbox / "deploy"
        for path in (home, tmp, deploy):
            path.mkdir(mode=0o700)
        env = os.environ.copy()
        env.update({
            "HOME": str(home),
            "TMPDIR": str(tmp),
            "MEGA2_DEPLOY_DIR": str(deploy),
            "MEGA2_PROJECT": "mega2",
        })
        for key in (
            "MEGA2_UPDATE_PG_DSN",
            "MEGA2_PG_DSN",
            "MEGA2_UPDATE_CANDIDATE_DIGEST",
            "MEGA2_UPDATE_CANDIDATES",
        ):
            env.pop(key, None)
        return subprocess.run(argv, capture_output=True, text=True, env=env)


def write_manifest(root):
    document = {
        "schema_version": 1,
        "deployment_id": "dep-fixture",
        "project": "mega2",
        "authority_root": str(Path(root)),
        "manifest_version": 1,
        "generation": 3,
        "authority_tx_id": 0,
        "challenge_state": "clean",
        "active_grant": None,
        "pinned_images": {},
    }
    path = Path(root) / "deployment-manifest.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def ready_world(self, root):
    path = write_manifest(root)
    spec, docker, pg = updater.open_world()
    docker.seed_v1_anchors(spec["project"], "dep-fixture", str(Path(root)))
    self.enterContext(mock.patch.dict(os.environ, {"MEGA2_LOCAL_AUTHORITY_DIR": str(Path(root) / "local-authority")}))
    updater._manifest().establish_local_authority_record(
        json.loads(path.read_text(encoding="utf-8"))["deployment_id"], spec["project"], root, docker
    )
    docker.calls.clear()  # Measure only calls made after fixture setup.
    return path, spec, docker, pg


class VarargsDocker:
    """Production-shaped client: ``run(*args)`` and no ``containers`` attribute."""

    def __init__(self, inner):
        self._inner = inner
        self.calls = inner.calls

    def run(self, *args):
        return self._inner.run(*args)


class Dl107Tests(unittest.TestCase):
    def test_dl107_old_image_must_be_locally_readable(self):
        spec = updater.base_spec()
        docker = updater.InMemoryDocker()
        with self.assertRaises(pg_precheck.PgPrecheckError) as caught:
            pg_precheck.require_old_images(docker, spec["services"])
        self.assertEqual(caught.exception.code, "OLD_IMAGE_UNREADABLE")
        docker.seed(spec)
        found = pg_precheck.require_old_images(docker, spec["services"])
        self.assertEqual(found["mega2"], spec["old_image_id"])
        self.assertTrue(any(call and call[0] == "ps" for call in docker.calls))
        self.assertTrue(any(call[:2] == ["image", "inspect"] for call in docker.calls))

    def test_dl107_live_image_id_is_required_even_when_the_local_image_exists(self):
        spec, docker, pg = updater.open_world()
        docker.containers["mega2"].pop("image_id", None)
        self.assertIn(spec["old_image_id"], docker.images)
        with self.assertRaises(updater.UpdateError) as caught:
            updater.precheck_runtime(spec, docker, pg)
        self.assertEqual(caught.exception.code, "OLD_IMAGE_UNREADABLE")
        spec, docker, pg = updater.open_world()
        docker.containers.clear()
        with self.assertRaises(updater.UpdateError) as empty:
            updater.precheck_runtime(spec, docker, pg)
        self.assertEqual(empty.exception.code, "OLD_IMAGE_UNREADABLE")

    def test_dl107_old_image_covers_every_service_and_live_id(self):
        spec, docker, _pg = updater.open_world()
        second = updater.make_container("megaui", image_id=spec["old_image_id"])
        spec["services"].append(second)
        docker.seed(spec)
        docker.images.discard(second["old_image_id"])
        with self.assertRaises(pg_precheck.PgPrecheckError) as caught:
            pg_precheck.require_old_images(docker, spec["services"])
        self.assertEqual(caught.exception.code, "OLD_IMAGE_UNREADABLE")
        docker.images.add(second["old_image_id"])
        spec["services"][0]["old_image_id"] = spec["candidate_image_id"]
        with self.assertRaises(pg_precheck.PgPrecheckError) as mismatched:
            pg_precheck.require_old_images(docker, spec["services"])
        self.assertEqual(mismatched.exception.code, "OLD_IMAGE_UNREADABLE")
        docker.containers["redis"] = updater.make_container("redis")
        spec["services"][0]["old_image_id"] = spec["old_image_id"]
        with self.assertRaises(pg_precheck.PgPrecheckError) as extra:
            pg_precheck.require_old_images(docker, spec["services"])
        self.assertEqual(extra.exception.code, "OLD_IMAGE_UNREADABLE")

    def test_dl107_varargs_docker_client_can_prove_images_and_compose(self):
        spec, docker, pg = updater.open_world()
        adapter = VarargsDocker(docker)
        self.assertFalse(hasattr(adapter, "containers"))
        report = updater.precheck_runtime(spec, adapter, pg)
        self.assertEqual(report["images"]["mega2"], spec["old_image_id"])
        self.assertEqual(report["compose_version"], "2.29.0")
        self.assertTrue(any(call and call[0] == "ps" for call in docker.calls))
        self.assertTrue(any(call[:3] == ["compose", "version", "--short"] for call in docker.calls))

    def test_dl107_compose_override_requires_minimum_version(self):
        with self.assertRaises(pg_precheck.PgPrecheckError) as caught:
            pg_precheck.require_compose("2.24.3")
        self.assertEqual(caught.exception.code, "COMPOSE_OVERRIDE_UNSUPPORTED")
        self.assertTrue(pg_precheck.require_compose("2.24.4"))
        self.assertTrue(pg_precheck.require_compose("2.29.0"))
        self.assertFalse(pg_precheck.compose_version_ok("2.24.4-rc.1"))
        self.assertFalse(pg_precheck.compose_version_ok("3garbage"))
        self.assertTrue(pg_precheck.compose_version_ok("v2.24.4"))
        self.assertTrue(pg_precheck.compose_version_ok("2.24.4-desktop.1"))
        self.assertTrue(pg_precheck.compose_version_ok("2.40.3+ds1-0ubuntu1~24.04.1"))

    def test_dl107_compose_probe_renders_override_and_ignores_spec_version(self):
        spec, docker, pg = updater.open_world()
        spec["compose_version"] = "2.24.3"
        report = updater.precheck_runtime(spec, docker, pg)
        self.assertEqual(report["compose_version"], "2.29.0")
        self.assertIn(["compose", "version", "--short"], docker.calls)
        rendered = [
            call for call in docker.calls
            if call and call[0] == "compose" and "config" in call and "--format" in call
        ]
        self.assertTrue(rendered)
        self.assertNotIn(["compose", "config", "--help"], docker.calls)
        docker.compose_version = "2.24.4-rc.1"
        with self.assertRaises(updater.UpdateError) as prerelease:
            updater.precheck_runtime(spec, docker, pg)
        self.assertEqual(prerelease.exception.code, "COMPOSE_OVERRIDE_UNSUPPORTED")
        docker.compose_version = "2.29.0"
        docker.compose_override = False
        with self.assertRaises(updater.UpdateError) as unsupported:
            updater.precheck_runtime(spec, docker, pg)
        self.assertEqual(unsupported.exception.code, "COMPOSE_OVERRIDE_UNSUPPORTED")

    def test_dl107_admin_url_required_for_both_shapes(self):
        urls = {
            "storage-only": "postgresql://mega_admin@db.internal:5432/postgres",
            "megaui": "postgresql://mega_admin@db.internal:5432/postgres",
        }
        self.assertTrue(pg_precheck.require_admin_urls(urls))
        for shape in ("storage-only", "megaui"):
            broken = dict(urls)
            broken[shape] = ""
            with self.assertRaises(pg_precheck.PgPrecheckError) as caught:
                pg_precheck.require_admin_urls(broken)
            self.assertEqual(caught.exception.code, "EXTERNAL_ADMIN_URL_INCOMPLETE")
        self.assertEqual(
            pg_precheck.parse_pg_url("postgresql://mega-admin@db.internal:5432/postgres")["role"],
            "mega-admin",
        )
        self.assertEqual(
            pg_precheck.parse_pg_url("postgresql://mega%5Fadmin@db.internal:5432/postgres")["role"],
            "mega_admin",
        )
        self.assertIsNotNone(
            pg_precheck.parse_pg_url(
                "postgresql://mega_admin@db.internal:5432/postgres?channel_binding=require"
            )
        )

    def test_dl107_admin_url_rejects_bad_port_and_export_url(self):
        urls = {
            "storage-only": "postgresql://mega_admin@db.internal:5432/postgres",
            "megaui": "postgresql://admin@db:bad/postgres",
        }
        with self.assertRaises(pg_precheck.PgPrecheckError) as caught:
            pg_precheck.require_admin_urls(urls)
        self.assertEqual(caught.exception.code, "EXTERNAL_ADMIN_URL_INCOMPLETE")
        good = {
            "storage-only": "postgresql://mega_admin@db.internal:5432/postgres",
            "megaui": "postgresql://mega_admin@db.internal:5432/postgres",
        }
        with self.assertRaises(pg_precheck.PgPrecheckError) as export_caught:
            pg_precheck.require_admin_urls(good, export_urls={"megaui": "http://not-a-dsn"})
        self.assertEqual(export_caught.exception.code, "EXTERNAL_EXPORT_URL_INVALID")
        spec, docker, pg = updater.open_world()
        spec["external_export_urls"] = {
            "megaui": "postgresql://reader@other.internal:5432/postgres",
        }
        with self.assertRaises(updater.UpdateError) as cluster:
            updater.precheck_runtime(spec, docker, pg)
        self.assertEqual(cluster.exception.code, "EXTERNAL_EXPORT_URL_INVALID")

    def test_dl107_megaui_mode_requires_both_managed_databases(self):
        spec, docker, pg = updater.open_world(mode="megaui", managed_dbs=["mega"])
        with self.assertRaises(updater.UpdateError) as caught:
            updater.precheck_runtime(spec, docker, pg)
        self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
        spec, docker, pg = updater.open_world()
        spec["tables"]["warehouse"] = ["items"]
        with self.assertRaises(updater.UpdateError) as extra:
            updater.precheck_runtime(spec, docker, pg)
        self.assertEqual(extra.exception.code, "UPDATE_PRECHECK_FAILED")

    def test_dl107_official_templates_name_their_databases(self):
        root = Path(__file__).resolve().parents[2]
        for name, mode in (("linux-megaui", "megaui"), ("linux-storage-only", "storage-only"),
                           ("macos-orbstack-megaui", "megaui"), ("macos-orbstack-storage-only", "storage-only")):
            text = (root / (name + "-compose.yml")).read_text(encoding="utf-8")
            engine = re.search(r"MEGA_DATABASE__DB_URL: (\S+)", text).group(1)
            env = {"MEGA2_UPDATE_BUSINESS_DSN": engine}
            if mode == "megaui":
                env["MEGA2_UPDATE_MEGAUI_DSN"] = re.search(r"\bDATABASE_URL: (\S+)", text).group(1)
            controller = {"MEGA2_UPDATE_PG_DSN": engine.replace("//mega2:", "//mega_admin:")}
            with self.subTest(name=name), tempfile.TemporaryDirectory() as raw, \
                    mock.patch.dict(os.environ, {**env, **controller}):
                spec = updater.base_spec(mode=mode, tables={}, sequences={})
                updater.apply_connections(spec, Path(raw), updater.InMemoryDocker(), controller)
                expected = ["mega2", "megaui"] if mode == "megaui" else ["mega2"]
                self.assertEqual(pg_precheck.managed_databases(spec), expected)
                with self.assertRaises(pg_precheck.PgPrecheckError):
                    pg_precheck.managed_databases(dict(spec, managed_dbs=["mega", "megaui"][:len(expected)]))

    def test_dl107_sequence_without_usage_alone_is_refused(self):
        spec, _docker, pg = updater.open_world()
        real = pg.query

        def query(sql, params=None):
            if sql.startswith("SELECT has_sequence_privilege"):
                return [[params[-1] != "USAGE"]]
            return real(sql, params)

        pg.query = query
        with self.assertRaises(pg_precheck.PgPrecheckError) as caught:
            pg_precheck.require_sequences(pg, spec["sequences"], spec["managed_dbs"], role="reader")
        self.assertEqual(caught.exception.message, "missing USAGE count 2 plus missing SELECT count 0")

    def test_dl107_access_share_uses_exporter_and_schema_qualified_locks(self):
        spec, _docker, pg = updater.open_world()
        spec["external_export_urls"] = {
            "megaui": "postgresql://reader@db.internal:5432/postgres",
        }
        identities = pg_precheck.prove_connected_identities(pg, spec)
        self.assertEqual(identities["export"], "reader")
        self.assertEqual(identities["business"], "mega_app")
        reads = pg_precheck.read_all_tables(
            pg, spec["tables"], managed_dbs=spec["managed_dbs"], role=identities["export"],
        )
        self.assertEqual(reads, 2)
        self.assertTrue(pg.access_share)
        self.assertEqual(pg.revokes, [])
        locks = [sql for sql, _params in pg.queries if "ACCESS SHARE" in sql]
        self.assertIn('LOCK TABLE "public"."items" IN ACCESS SHARE MODE NOWAIT', locks)
        self.assertIn('LOCK TABLE "public"."pages" IN ACCESS SHARE MODE NOWAIT', locks)
        lock_roles = {
            role for role, _db, sql in pg.query_sessions if "ACCESS SHARE" in sql
        }
        self.assertEqual(lock_roles, {"reader"})
        self.assertTrue(any(sql == "ROLLBACK" for sql, _params in pg.queries))

    def test_dl107_same_table_name_in_two_schemas_is_locked_separately(self):
        spec, docker, pg = updater.open_world()
        pg.catalog_by_db["mega"] = [
            pg._table_row("mega", "items", 101, schema="app"),
            pg._table_row("mega", "items", 102, schema="public"),
        ]
        spec["tables"]["mega"] = [
            {"schema": "app", "name": "items"},
            {"schema": "public", "name": "items"},
        ]
        report = updater.precheck_runtime(spec, docker, pg)
        self.assertEqual(report["table_reads"], 3)
        locks = [sql for sql, _params in pg.queries if sql.startswith("LOCK TABLE")]
        self.assertIn('LOCK TABLE "app"."items" IN ACCESS SHARE MODE NOWAIT', locks)
        self.assertIn('LOCK TABLE "public"."items" IN ACCESS SHARE MODE NOWAIT', locks)

    def test_dl107_materialized_view_is_read_without_lock_table(self):
        spec, docker, pg = updater.open_world()
        pg.catalog_by_db["mega"] = [pg._table_row("mega", "items", 101, kind="m")]
        report = updater.precheck_runtime(spec, docker, pg)
        self.assertEqual(report["table_reads"], 2)
        locks = [sql for sql, _params in pg.queries if sql.startswith("LOCK TABLE")]
        self.assertEqual(locks, ['LOCK TABLE "public"."pages" IN ACCESS SHARE MODE NOWAIT'])
        self.assertTrue(any(sql == 'SELECT 1 FROM "public"."items"' for sql, _params in pg.queries))

    def test_dl107_failed_table_read_rolls_back_the_transaction(self):
        spec, _docker, pg = updater.open_world()
        pg.catalog_by_db["mega"] = [pg._table_row("mega", "other", 303)]
        with self.assertRaises(pg_precheck.PgPrecheckError) as caught:
            pg_precheck.read_all_tables(pg, spec["tables"], managed_dbs=spec["managed_dbs"], role="mega_admin")
        self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
        statements = [sql for sql, _params in pg.queries]
        self.assertIn("BEGIN ISOLATION LEVEL READ COMMITTED READ ONLY", statements)
        self.assertEqual(statements[-1], "ROLLBACK")

    def test_dl107_catalog_not_an_empty_caller_map_proves_the_read(self):
        spec, _docker, pg = updater.open_world()
        reads = pg_precheck.read_all_tables(pg, {}, managed_dbs=spec["managed_dbs"], role="mega_admin")
        self.assertEqual(reads, 2)
        self.assertTrue(any("AS selectable" in sql for sql, _params in pg.queries))
        pg.catalog_by_db["mega"] = [{"name": "items"}]
        with self.assertRaises(pg_precheck.PgPrecheckError) as caught:
            pg_precheck.read_all_tables(pg, spec["tables"], managed_dbs=["mega"], role="mega_admin")
        self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")

    def test_dl107_every_sequence_needs_usage_and_select(self):
        spec, _docker, pg = updater.open_world()
        self.assertTrue(
            pg_precheck.require_sequences(
                pg, spec["sequences"], managed_dbs=spec["managed_dbs"], role="reader",
            )
        )
        privileges = [params[2] for sql, params in pg.queries if sql.startswith("SELECT has_sequence_privilege")]
        self.assertIn("USAGE", privileges)
        self.assertIn("SELECT", privileges)
        roles = {params[0] for sql, params in pg.queries if sql.startswith("SELECT has_sequence_privilege")}
        self.assertEqual(roles, {"reader"})
        pg.sequence_priv = False
        with self.assertRaises(pg_precheck.PgPrecheckError) as caught:
            pg_precheck.require_sequences(pg, spec["sequences"], managed_dbs=spec["managed_dbs"], role="reader")
        self.assertEqual(caught.exception.code, "SEQUENCE_PRIVILEGE_MISSING")
        self.assertIn("missing USAGE count", caught.exception.message)
        self.assertIn("missing SELECT count", caught.exception.message)

    def test_dl107_empty_sequence_list_still_reads_the_catalog(self):
        spec, docker, pg = updater.open_world()
        spec["sequences"] = {"mega": [], "megaui": []}
        pg.sequence_priv = False
        with self.assertRaises(updater.UpdateError) as caught:
            updater.precheck_runtime(spec, docker, pg)
        self.assertEqual(caught.exception.code, "SEQUENCE_PRIVILEGE_MISSING")
        self.assertTrue(any("relkind = 'S'" in sql for sql, _params in pg.queries))

    def test_dl107_sequence_privileges_are_independent_per_database(self):
        spec, _docker, pg = updater.open_world()
        pg.sequence_priv = {
            ("mega", "USAGE"): True,
            ("mega", "SELECT"): True,
            ("megaui", "USAGE"): True,
            ("megaui", "SELECT"): False,
        }
        with self.assertRaises(pg_precheck.PgPrecheckError) as caught:
            pg_precheck.require_sequences(pg, spec["sequences"], managed_dbs=spec["managed_dbs"], role="mega_admin")
        self.assertEqual(caught.exception.code, "SEQUENCE_PRIVILEGE_MISSING")
        self.assertIn("missing SELECT count 1", caught.exception.message)
        self.assertIn("missing USAGE count 0", caught.exception.message)

    def test_dl107_business_dsn_needs_create(self):
        spec, _docker, pg = updater.open_world()
        self.assertTrue(pg_precheck.require_create(pg, spec["managed_dbs"], spec["business_dsn"], spec=spec))
        pg.schema_create = False
        with self.assertRaises(pg_precheck.PgPrecheckError) as caught:
            pg_precheck.require_create(pg, spec["managed_dbs"], spec["business_dsn"], spec=spec)
        self.assertEqual(caught.exception.code, "CREATE_PRIVILEGE_MISSING")
        pg.schema_create = True
        with self.assertRaises(pg_precheck.PgPrecheckError) as missing:
            pg_precheck.require_create(pg, spec["managed_dbs"], None, spec=spec)
        self.assertEqual(missing.exception.code, "CREATE_PRIVILEGE_MISSING")
        spec["business_roles"] = {"mega": "mega_app", "megaui": "web_app"}
        pg.schema_deny.add(("megaui", "web_app"))
        with self.assertRaises(pg_precheck.PgPrecheckError) as per_db:
            pg_precheck.require_create(pg, spec["managed_dbs"], spec["business_dsn"], spec=spec)
        self.assertEqual(per_db.exception.code, "CREATE_PRIVILEGE_MISSING")

    def test_dl107_each_dsn_proves_its_own_role_and_database(self):
        spec = updater.base_spec(
            mode="megaui",
            business_dsn="postgresql://mega_app@db:5432/mega",
            megaui_dsn="postgresql://web_app@db:5432/megaui",
            migrator_dsn="postgresql://web_migrator@db:5432/megaui",
            external_mega2_migrator_url="postgresql://engine@db:5432/mega",
            external_admin_urls={"megaui": "postgresql://admin@db:5432/postgres"},
            external_export_urls={"megaui": "postgresql://exporter@db:5432/postgres"},
        )

        class Sessions:
            def __init__(self, borrowed=None):
                self.borrowed = borrowed
                self.seen = []

            def use(self, db, role=None):
                self.session = (role, db)

            def query(self, sql, params=None):
                self.seen.append(self.session)
                role, db = self.session
                return [["admin" if role == self.borrowed else role, db]]

        good = Sessions()
        pg_precheck.prove_connected_identities(good, spec)
        self.assertEqual(set(good.seen), {
            ("admin", "postgres"), ("admin", "mega"), ("admin", "megaui"),
            ("exporter", "postgres"), ("exporter", "mega"), ("exporter", "megaui"),
            ("mega_app", "mega"), ("web_app", "megaui"), ("web_migrator", "megaui"), ("engine", "mega"),
        })
        for role in ("exporter", "mega_app", "web_app", "web_migrator", "engine"):
            with self.assertRaises(pg_precheck.PgPrecheckError):
                pg_precheck.prove_connected_identities(Sessions(role), spec)

    def test_dl107_rls_reads_must_agree(self):
        spec, _docker, pg = updater.open_world()
        self.assertTrue(pg_precheck.require_rls(pg, spec["managed_dbs"], role="reader"))
        roles = {role for role, _db, sql in pg.query_sessions if "AS selectable" in sql}
        self.assertEqual(roles, {"reader"})
        pg.rls_flip = True
        with self.assertRaises(pg_precheck.PgPrecheckError) as caught:
            pg_precheck.require_rls(pg, spec["managed_dbs"], role="reader")
        self.assertEqual(caught.exception.code, "RLS_READ_MISMATCH")

    def test_dl107_rls_drift_on_the_same_relation_is_refused(self):
        for drift in ({"selectable": False}, {"rls": True, "force": True}, {"owner": True}, {"bypass": True},
                      {"force": True}):
            spec, _docker, pg = updater.open_world()
            pg.rls_flip, pg.rls_drift = True, drift
            with self.subTest(drift=drift), self.assertRaises(pg_precheck.PgPrecheckError) as caught:
                pg_precheck.require_rls(pg, spec["managed_dbs"], role="reader")
            self.assertEqual(caught.exception.code, "RLS_READ_MISMATCH")
            self.assertIn("changed", str(caught.exception))
        # Two equal reads do not help when the reader cannot see every row.
        spec, _docker, pg = updater.open_world()
        for row in pg.catalog_by_db["mega"]:
            row.update(rls=True, force=True, bypass=False)
        with self.assertRaises(pg_precheck.PgPrecheckError) as hidden:
            pg_precheck.require_rls(pg, spec["managed_dbs"], role="reader")
        self.assertIn("not fully visible", str(hidden.exception))

    def test_dl107_distinct_export_reader_leaves_the_controller_proof_intact(self):
        with tempfile.TemporaryDirectory() as raw:
            _path, spec, docker, pg = ready_world(self, Path(raw))
            reader = "postgresql://reader@db.internal:5432/postgres"
            spec.update(export_role="reader", external_export_urls={"megaui": reader, "storage-only": reader})
            updater._live_precheck(spec, docker, pg)
            self.assertEqual(pg.current_role, "reader")
            result = updater.precheck_foundations(spec, raw, docker, pg)
            self.assertTrue(result["committed"])
            proofs = {role for role, _db, sql in pg.query_sessions if "rolcreaterole" in sql}
            self.assertEqual(proofs, {"mega_admin"})
            locks = {role for role, _db, sql in pg.query_sessions if "ACCESS SHARE" in sql}
            self.assertEqual(locks, {"reader"})

    def test_dl107_prepared_count_requires_one_row_for_the_managed_set(self):
        spec, _docker, pg = updater.open_world()
        self.assertEqual(pg_precheck.require_no_prepared(pg, spec["managed_dbs"]), 0)
        sql, params = [item for item in pg.queries if "pg_prepared_xacts" in item[0]][-1]
        self.assertIn("ANY(%s)", sql)
        self.assertEqual(list(params[0]), spec["managed_dbs"])
        with self.assertRaises(pg_precheck.PgPrecheckError) as caught:
            pg_precheck.require_no_prepared(pg, [])
        self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
        pg.query = lambda sql, params=None: []
        with self.assertRaises(pg_precheck.PgPrecheckError) as missing:
            pg_precheck.require_no_prepared(pg, spec["managed_dbs"])
        self.assertEqual(missing.exception.code, "UPDATE_PRECHECK_FAILED")

    def test_dl107_prepared_transactions_must_be_zero(self):
        spec, _docker, pg = updater.open_world()
        self.assertEqual(pg_precheck.require_no_prepared(pg, spec["managed_dbs"]), 0)
        pg.prepared = 2
        with self.assertRaises(pg_precheck.PgPrecheckError) as caught:
            pg_precheck.require_no_prepared(pg, spec["managed_dbs"])
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_PREPARED_XACTS_PRESENT")

    def test_dl107_runtime_runs_before_adoption_and_revoke(self):
        spec, docker, pg = updater.open_world()
        spec["external_export_urls"] = {
            "megaui": "postgresql://reader@db.internal:5432/postgres",
        }
        report = updater.precheck_runtime(spec, docker, pg)
        self.assertEqual(report["table_reads"], 2)
        self.assertEqual(pg.revokes, [])
        statements = [sql for sql, _params in pg.queries]
        first_lock = next(index for index, sql in enumerate(statements) if "ACCESS SHARE" in sql)
        first_sequence = next(
            index for index, sql in enumerate(statements) if sql.startswith("SELECT has_sequence_privilege")
        )
        prepared_at = next(index for index, sql in enumerate(statements) if "pg_prepared_xacts" in sql)
        self.assertLess(first_lock, prepared_at)
        self.assertLess(first_sequence, prepared_at)
        self.assertFalse(any("REVOKE CONNECT" in sql for sql in statements))
        read_roles = {
            role for role, db, sql in pg.query_sessions
            if db in spec["managed_dbs"] and ("ACCESS SHARE" in sql or "has_sequence_privilege" in sql or "AS selectable" in sql)
        }
        self.assertEqual(read_roles, {"reader"})
        pg.revokes.append("mega")
        with self.assertRaises(updater.UpdateError) as caught:
            updater.precheck_runtime(spec, docker, pg)
        self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")

    def test_dl107_foundations_keep_dl21_and_dl137_and_refuse_runtime_faults_alone(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            path, spec, docker, pg = ready_world(self, root)
            before = path.read_bytes()
            result = updater.precheck_foundations(spec, root, docker, pg, dry_run=True)
            self.assertTrue(result["dry_run"])
            self.assertEqual(result["write_locks"], 0)
            self.assertEqual(path.read_bytes(), before)
            self.assertTrue(any("rolcreaterole" in sql for sql, _params in pg.queries))
            self.assertTrue(any("ACCESS SHARE" in sql for sql, _params in pg.queries))
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            path, spec, docker, pg = ready_world(self, root)
            before = path.read_bytes()
            pg.prepared = 1
            with self.assertRaises(updater.UpdateError) as prepared:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(prepared.exception.code, "EXTERNAL_PG_PREPARED_XACTS_PRESENT")
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(pg.revokes, [])
            self.assertEqual(updater.mutating_docker_calls(docker), [])
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            path, spec, docker, pg = ready_world(self, root)
            before = path.read_bytes()
            spec["business_dsn"] = "postgresql://web_app@db.internal:5432/mega"
            pg.schema_deny.add(("mega", "web_app"))
            pg.schema_deny.add(("megaui", "web_app"))
            with self.assertRaises(updater.UpdateError) as create:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(create.exception.code, "CREATE_PRIVILEGE_MISSING")
            self.assertEqual(path.read_bytes(), before)
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            path, spec, docker, pg = ready_world(self, root)
            before = path.read_bytes()
            pg.rolcreaterole = False
            with self.assertRaises(updater.UpdateError) as createrole:
                updater.precheck_foundations(spec, root, docker, pg, dry_run=True)
            self.assertEqual(createrole.exception.code, "BACKUP_CONSISTENCY_UNPROVABLE")
            self.assertEqual(path.read_bytes(), before)
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            path, spec, docker, pg = ready_world(self, root)
            before = path.read_bytes()
            with self.assertRaises(updater.UpdateError) as skipped:
                updater.precheck_foundations(spec, root, docker, pg, argv=["--skip-pre-backup=true"])
            self.assertEqual(skipped.exception.code, "UPDATE_PRECHECK_FAILED")
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(docker.calls, [])


def _seed_preimage(pg):
    pg.role_oids["worker"] = 13
    pg.role_connlimits = {"mega_app": -1, "worker": 5}
    pg.db_connlimits = {"mega": 40, "megaui": 12}
    pg.role_settings = {
        "mega": [
            {"role": 0, "config": ["work_mem=4MB"]},
            {"role": 12, "config": ["search_path=public"]},
        ],
        "megaui": [{"role": 13, "config": ["statement_timeout=5s"]}],
    }
    pg.schema_acl_by_db = {
        "mega": [
            {
                "schema": "public", "nspowner": 10, "nspacl": ["mega_app=U/mega_admin"],
                "relname": None, "relacl": None, "owner": None, "kind": None,
                "nspoid": 11, "reloid": None,
            },
            {
                "schema": "public", "nspowner": 10, "nspacl": ["mega_app=U/mega_admin"],
                "relname": "items", "relacl": ["mega_app=r/mega_admin"], "owner": "mega_admin",
                "kind": "r", "nspoid": 11, "reloid": 101,
            },
            {
                "schema": "empty", "nspowner": 10, "nspacl": ["app=UC/control"],
                "relname": None, "relacl": None, "owner": None, "kind": None,
                "nspoid": 14, "reloid": None,
            },
        ],
        "megaui": [
            {
                "schema": "web", "nspowner": 10, "nspacl": None,
                "relname": "accounts", "relacl": ["mega_app=r/mega_admin"], "owner": "mega_admin",
                "kind": "r", "nspoid": 12, "reloid": 201,
            },
        ],
    }
    pg.default_acl_by_db = {
        "mega": [{"role": "mega_admin", "schema": "public", "objtype": "r", "acl": ["mega_app=r/mega_admin"]}],
        "megaui": [],
    }


def _readonly_statement(sql):
    text = sql.strip().rstrip(";").lstrip()
    head = text.split(None, 1)[0].upper()
    if head in {"SELECT", "ROLLBACK"}:
        upper = text.upper()
        return (
            "REVOKE " not in upper
            and not upper.startswith("GRANT ")
            and " GRANT " not in upper
            and "PG_TERMINATE_BACKEND" not in upper
        )
    if head == "BEGIN":
        return "READ ONLY" in text.upper()
    if head == "SET":
        return text.upper().startswith("SET LOCAL")
    if head == "LOCK" or text.upper().startswith("DO "):
        return "ACCESS SHARE" in text.upper() or "LOCK TABLE" in text.upper() or "SELECT 1 FROM" in text.upper()
    return False


class Dl138Tests(unittest.TestCase):
    def test_dl138_precheck_runtime_returns_full_json_preimage(self):
        spec, docker, pg = updater.open_world()
        _seed_preimage(pg)
        before = pg.postgres_acl
        report = updater.precheck_runtime(spec, docker, pg)
        captured = report["preimage"]
        json.dumps(captured)
        self.assertEqual(captured["orig_managed_db_acl"]["mega"], pg.datacl["mega"])
        self.assertEqual(captured["orig_datacl"]["megaui"], pg.datacl["megaui"])
        self.assertEqual(
            captured["orig_managed_db_settings"]["mega"],
            [{"role": 0, "config": ["work_mem=4MB"]}, {"role": 12, "config": ["search_path=public"]}],
        )
        self.assertEqual(captured["orig_connlimit"]["mega"], 40)
        self.assertEqual(captured["orig_connlimit"]["megaui"], 12)
        self.assertEqual(captured["orig_role_connlimits"]["worker"], 5)
        empty = [
            row for row in captured["orig_schema_table_acl"]["mega"]
            if row["schema"] == "empty" and row["relname"] is None
        ]
        self.assertEqual(empty[0]["nspacl"], ["app=UC/control"])
        self.assertEqual(captured["orig_default_acl"]["mega"][0]["objtype"], "r")
        self.assertEqual(captured["lock_phase"], "unmodified")
        self.assertEqual(captured["apply_order"], ["mega", "megaui"])
        self.assertEqual(captured["postgres_acl"], before)
        self.assertEqual(pg.postgres_acl, before)
        self.assertEqual(pg.postgres_acl_writes, 0)
        self.assertTrue(all(_readonly_statement(sql) for sql, _params in pg.queries))
        self.assertFalse(any("REVOKE" in sql or "GRANT" in sql for sql, _params in pg.queries))
        sessions = {
            db for _role, db, sql in pg.query_sessions
            if "nspacl" in sql or sql.strip() == "SELECT current_database() AS current_database"
        }
        self.assertTrue({"mega", "megaui"} <= sessions)

    def test_dl138_null_datacl_is_kept_and_missing_row_is_not_null(self):
        spec, docker, pg = updater.open_world()
        _seed_preimage(pg)
        pg.datacl["mega"] = None
        nulled = updater.precheck_runtime(spec, docker, pg)["preimage"]
        self.assertIsNone(nulled["orig_managed_db_acl"]["mega"])
        self.assertIn("mega", nulled["orig_managed_db_acl"])
        spec, docker, pg = updater.open_world()
        _seed_preimage(pg)
        del pg.datacl["megaui"]
        with self.assertRaises(updater.UpdateError) as missing:
            updater.precheck_runtime(spec, docker, pg)
        self.assertEqual(missing.exception.code, "MANAGED_DB_MISSING")

    def test_dl138_malformed_rows_are_not_sql_null(self):
        spec, docker, pg = updater.open_world()
        _seed_preimage(pg)

        def missing_acl(sql, params):
            if "datconnlimit" in sql:
                return pg._database_rows()
            return [{"datname": "mega"}]

        pg.catalog_row_override = missing_acl
        with self.assertRaises(updater.UpdateError) as missing_key:
            updater.precheck_runtime(spec, docker, pg)
        self.assertEqual(missing_key.exception.code, "UPDATE_PRECHECK_FAILED")
        spec, docker, pg = updater.open_world()
        _seed_preimage(pg)

        def wrong_name(sql, params):
            if "datconnlimit" in sql:
                return pg._database_rows()
            return [{"datname": "other", "datacl": pg.datacl.get("mega")}]

        pg.catalog_row_override = wrong_name
        with self.assertRaises(updater.UpdateError) as mismatched:
            updater.precheck_runtime(spec, docker, pg)
        self.assertEqual(mismatched.exception.code, "UPDATE_PRECHECK_FAILED")

    def test_dl138_misrouted_session_is_refused_even_when_relations_are_empty(self):
        spec, docker, pg = updater.open_world()
        _seed_preimage(pg)
        pg.schema_acl_by_db["megaui"] = []
        pg.misroute_databases.add("megaui")
        with self.assertRaises(updater.UpdateError) as caught:
            updater.precheck_runtime(spec, docker, pg)
        self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
        self.assertIn("megaui", caught.exception.message)

    def test_dl138_snapshot_is_detached_from_later_catalog_mutation(self):
        spec, docker, pg = updater.open_world()
        _seed_preimage(pg)
        captured = updater.capture_preimage(pg, spec["managed_dbs"])
        pg.role_settings["mega"][0]["config"].append("work_mem=8MB")
        pg.schema_acl_by_db["mega"][2]["nspacl"].append("extra=U/control")
        self.assertEqual(captured["orig_managed_db_settings"]["mega"][0]["config"], ["work_mem=4MB"])
        self.assertEqual(captured["orig_schema_table_acl"]["mega"][2]["nspacl"], ["app=UC/control"])
        self.assertEqual(pg.revokes, [])

    def test_dl138_acl_drift_and_postgres_acl_stay_visible_across_precheck(self):
        spec, docker, pg = updater.open_world()
        _seed_preimage(pg)
        before = pg.postgres_acl
        pg.postgres_acl_flip = True
        with self.assertRaises(updater.UpdateError) as flipped:
            updater.precheck_runtime(spec, docker, pg)
        self.assertEqual(flipped.exception.code, "POSTGRES_ACL_CHANGED")
        spec, docker, pg = updater.open_world()
        _seed_preimage(pg)
        pg.managed_acl_flip = True
        with self.assertRaises(updater.UpdateError) as drifted:
            updater.precheck_runtime(spec, docker, pg)
        self.assertEqual(drifted.exception.code, "POSTGRES_ACL_CHANGED")
        spec, docker, pg = updater.open_world()
        _seed_preimage(pg)
        updater.precheck_runtime(spec, docker, pg)
        self.assertEqual(pg.postgres_acl, before)
        self.assertEqual(pg.postgres_acl_writes, 0)
        self.assertTrue(pg.queries)
        self.assertTrue(all(_readonly_statement(sql) for sql, _params in pg.queries))

    def test_dl138_sampling_guard_rejects_writes_and_stacked_selects(self):
        with self.assertRaises(pg_precheck.PgPrecheckError) as stacked:
            pg_precheck.require_readonly_sql("SELECT 1; REVOKE CONNECT ON DATABASE postgres FROM PUBLIC")
        self.assertEqual(stacked.exception.code, "UPDATE_PRECHECK_FAILED")
        with self.assertRaises(pg_precheck.PgPrecheckError) as terminate:
            pg_precheck.require_readonly_sql("SELECT pg_terminate_backend(1)")
        self.assertEqual(terminate.exception.code, "UPDATE_PRECHECK_FAILED")
        with self.assertRaises(pg_precheck.PgPrecheckError) as revoke:
            pg_precheck.require_readonly_sql("REVOKE CONNECT ON DATABASE postgres FROM PUBLIC")
        self.assertEqual(revoke.exception.code, "UPDATE_PRECHECK_FAILED")
        self.assertTrue(pg_precheck.require_readonly_sql("SELECT current_database() AS current_database"))
        spec, _docker, pg = updater.open_world()
        _seed_preimage(pg)
        updater.capture_preimage(pg, spec["managed_dbs"])
        self.assertTrue(any(sql.startswith("BEGIN") and "READ ONLY" in sql for sql, _params in pg.queries))
        self.assertTrue(any(sql.strip() == "ROLLBACK" for sql, _params in pg.queries))
        self.assertEqual(pg.revokes, [])
        self.assertEqual(pg.grants, [])

    def test_dl138_invalid_export_url_is_refused_by_runtime_precheck(self):
        spec, docker, pg = updater.open_world()
        spec["external_export_urls"] = {"megaui": "not-a-url"}
        with self.assertRaises(updater.UpdateError) as caught:
            updater.precheck_runtime(spec, docker, pg)
        self.assertEqual(caught.exception.code, "EXTERNAL_EXPORT_URL_INVALID")
        self.assertEqual(pg.revokes, [])

    def test_dl138_connlimit_change_is_visible_in_the_preimage(self):
        spec, docker, pg = updater.open_world()
        _seed_preimage(pg)
        first = updater.precheck_runtime(spec, docker, pg)["preimage"]["orig_connlimit"]["mega"]
        spec, docker, pg = updater.open_world()
        _seed_preimage(pg)
        pg.db_connlimits["mega"] = 7
        second = updater.precheck_runtime(spec, docker, pg)["preimage"]["orig_connlimit"]["mega"]
        self.assertEqual(first, 40)
        self.assertEqual(second, 7)
        self.assertNotEqual(first, second)


class ShellEntryPointTests(unittest.TestCase):
    """`sh_40_ops.sh` keeps `update` wired into the updater module."""

    def test_dl107_update_entry_point_dispatches(self):
        sh = Path(__file__).resolve().parents[2] / "scripts" / "deploy_local" / "sh_40_ops.sh"
        checked = subprocess.run(["bash", str(sh), "update", "--check"], capture_output=True, text=True)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertIn("UPDATE_CHECK_READONLY", checked.stdout)
        self.assertNotIn("UPDATE_CHECK_NOT_YET_ENABLED", checked.stdout + checked.stderr)
        plain = _isolated_update(["bash", str(sh), "update", "--dry-run"])
        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertIn("UPDATE_DRY_RUN_PREFLIGHT", plain.stdout)
        self.assertNotIn("UPDATE_NOT_YET_ENABLED", plain.stdout + plain.stderr)
        bundle = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        closed = _isolated_update([str(bundle), "--non-interactive", "update"])
        self.assertNotEqual(closed.returncode, 0)
        self.assertNotIn("UPDATE_NOT_YET_ENABLED", closed.stdout + closed.stderr)
        self.assertIn("UPDATE_PRECHECK_FAILED", closed.stdout + closed.stderr)

    def test_dl138_update_entry_stays_closed(self):
        self.assertTrue(updater.UPDATE_CLI_OPEN)
        root = Path(__file__).resolve().parents[2]
        sh = root / "scripts" / "deploy_local" / "sh_40_ops.sh"
        script = root / "deploy-local.sh"
        adapter = _isolated_update(["bash", str(sh), "update"])
        self.assertEqual(adapter.returncode, 2, adapter.stderr)
        self.assertNotIn("UPDATE_NOT_YET_ENABLED", adapter.stderr)
        self.assertIn("UPDATE_PRECHECK_FAILED", adapter.stderr)
        dry = _isolated_update(["bash", str(sh), "update", "--dry-run"])
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("UPDATE_DRY_RUN_PREFLIGHT", dry.stdout)
        front = _isolated_update([str(script), "--non-interactive", "update"])
        self.assertEqual(front.returncode, 2, front.stderr)
        self.assertNotIn("UPDATE_NOT_YET_ENABLED", front.stdout + front.stderr)
        self.assertIn("UPDATE_PRECHECK_FAILED", front.stdout + front.stderr)
        front_dry = _isolated_update([str(script), "--non-interactive", "update", "--dry-run"])
        self.assertEqual(front_dry.returncode, 0, front_dry.stderr)
        self.assertIn("UPDATE_DRY_RUN_PREFLIGHT", front_dry.stdout)


class GuardTests(unittest.TestCase):
    def test_dl107_card_tests_have_no_skip_and_every_method_asserts(self):
        source = Path(__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        banned = {"skip", "skip" + "If", "skip" + "Unless", "Skip" + "Test"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                self.assertNotIn(node.id, banned)
            if isinstance(node, ast.Attribute):
                self.assertNotIn(node.attr, banned)
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, ast.FunctionDef) and item.name.startswith("test_"):
                        asserts = [
                            child for child in ast.walk(item)
                            if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)
                            and child.func.attr.startswith("assert")
                        ]
                        self.assertTrue(asserts, item.name)


if __name__ == "__main__":
    unittest.main()
