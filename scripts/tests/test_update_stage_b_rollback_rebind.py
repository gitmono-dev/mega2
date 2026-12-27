"""DL-113: cold rollback, identity rebind and prepared-transaction drain."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import updater


def arm(spec, docker, pg, root, probe=False):
    fence = updater.new_fence(spec)
    fence["subphase"] = "stage_b_mutating"
    fence["orig_managed_db_acl"] = {db: pg.saved_acl[db] for db in spec["managed_dbs"]}
    fence["old_image_id"] = spec["old_image_id"]
    if probe:
        fence["help_probe"] = {
            "old": {"target_server_address": True, "pull_never": True},
            "candidate": {"target_server_address": True, "pull_never": True},
        }
    updater.write_fence(root, fence)


class Dl113Tests(unittest.TestCase):
    def test_dl113_physical_binding_without_dep_is_unsupported(self):
        spec, docker, pg = updater.open_world(physical_binding=True, needs_rebind=False, dep_dl_07=False)
        with tempfile.TemporaryDirectory() as root:
            updater.record_help_probe(docker, root)
            with self.assertRaises(updater.UpdateError) as precheck:
                updater.rebind_precheck(spec, docker, root, pg)
            self.assertEqual(precheck.exception.code, "MEGA2_IDENTITY_REBIND_UNSUPPORTED")
            self.assertEqual(pg.revokes, [])
            self.assertEqual(updater.stop_count(docker), 0)
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(updater.UpdateError) as early:
                updater.run_stage_a(spec, root, docker, pg)
            self.assertEqual(early.exception.code, "MEGA2_IDENTITY_REBIND_UNSUPPORTED")
            self.assertFalse(updater.fence_path(root).exists())
            self.assertEqual(docker.tags, {})
            self.assertEqual(pg.revokes, [])
            self.assertEqual(updater.stop_count(docker), 0)
        with tempfile.TemporaryDirectory() as root:
            arm(spec, docker, pg, root, probe=True)
            with self.assertRaises(updater.UpdateError) as blocked:
                updater.rollback_stage_b(spec, root, docker, pg)
            self.assertEqual(blocked.exception.code, "MEGA2_IDENTITY_REBIND_UNSUPPORTED")
            self.assertEqual(pg.revokes, [])
            self.assertEqual(pg.grants, [])
            self.assertEqual(updater.load_fence(root)["subphase"], "stage_b_mutating")

    def test_dl113_cold_pgdata_is_byte_identical(self):
        with tempfile.TemporaryDirectory() as root:
            src = Path(root) / "src"
            dst = Path(root) / "dst"
            (src / "base").mkdir(parents=True)
            (src / "base" / "PG_VERSION").write_bytes(b"16\n")
            result = updater.cold_pgdata_rollback(
                src, dst, bridge_recorded="172.18.0.2", bridge_live="172.18.0.2",
            )
            self.assertEqual(result["hash"], updater.tree_hash(src))
            self.assertEqual((dst / "base" / "PG_VERSION").read_bytes(), b"16\n")
            self.assertEqual(updater.tree_hash(dst), updater.tree_hash(src))
            self.assertFalse((Path(root) / "dst.partial").exists())

    def test_dl113_bridge_drift_refuses_before_copy(self):
        spec, docker, pg = updater.open_world(bridge_live="172.18.0.9")
        with tempfile.TemporaryDirectory() as root:
            src = Path(root) / "src"
            dst = Path(root) / "dst"
            src.mkdir()
            (src / "PG_VERSION").write_text("16\n", encoding="utf-8")
            with self.assertRaises(updater.UpdateError) as caught:
                updater.cold_pgdata_rollback(
                    src, dst, bridge_recorded="172.18.0.2", bridge_live="172.18.0.9",
                )
            self.assertEqual(caught.exception.code, "MEGA2_IDENTITY_REBIND_UNSUPPORTED")
            self.assertFalse(dst.exists())
            arm(spec, docker, pg, root)
            with self.assertRaises(updater.UpdateError) as blocked:
                updater.rollback_stage_b(spec, root, docker, pg)
            self.assertEqual(blocked.exception.code, "MEGA2_IDENTITY_REBIND_UNSUPPORTED")
            self.assertEqual(pg.revokes, [])
            self.assertEqual(updater.load_fence(root)["subphase"], "stage_b_mutating")

    def test_dl113_cold_rollback_uses_gc06_stub(self):
        with tempfile.TemporaryDirectory() as root:
            src = Path(root) / "src"
            dst = Path(root) / "dst"
            src.mkdir()
            probe = {"old": {"target_server_address": True, "pull_never": True}}
            with self.assertRaises(updater.UpdateError) as caught:
                updater.cold_pgdata_rollback(
                    src, dst, bridge_recorded="172.18.0.2", bridge_live="172.18.0.2",
                    probe=probe, requested="10.9.9.9", expected="10.0.0.8",
                )
            self.assertEqual(caught.exception.code, "GC06_TARGET_MISMATCH")
            self.assertFalse(dst.exists())
            missing = {"old": {"target_server_address": False, "pull_never": True}}
            with self.assertRaises(updater.UpdateError) as unsupported:
                updater.cold_pgdata_rollback(
                    src, dst, bridge_recorded="172.18.0.2", bridge_live="172.18.0.2",
                    probe=missing, requested="10.0.0.8", expected="10.0.0.8",
                )
            self.assertEqual(unsupported.exception.code, "GC06_UNSUPPORTED")
            self.assertFalse(dst.exists())
        spec, docker, pg = updater.open_world(requested_target="10.9.9.9")
        with tempfile.TemporaryDirectory() as root:
            arm(spec, docker, pg, root)
            with self.assertRaises(updater.UpdateError) as absent:
                updater.rollback_stage_b(spec, root, docker, pg)
            self.assertEqual(absent.exception.code, "UPDATE_PRECHECK_FAILED")
            self.assertEqual(updater.load_fence(root)["subphase"], "stage_b_mutating")
            arm(spec, docker, pg, root, probe=True)
            with self.assertRaises(updater.UpdateError) as mismatch:
                updater.rollback_stage_b(spec, root, docker, pg)
            self.assertEqual(mismatch.exception.code, "GC06_TARGET_MISMATCH")
            self.assertEqual(pg.grants, [])

    def test_dl113_sql_catalog_oracle(self):
        _spec, _docker, pg = updater.open_world()
        pg.system_identifier = "9"
        with tempfile.TemporaryDirectory() as root:
            src = Path(root) / "src"
            dst = Path(root) / "dst"
            src.mkdir()
            with self.assertRaises(updater.UpdateError) as caught:
                updater.cold_pgdata_rollback(
                    src, dst, bridge_recorded="172.18.0.2", bridge_live="172.18.0.2",
                    identity_recorded="1", pg=pg,
                )
            self.assertEqual(caught.exception.code, "PG_IDENTITY_METADATA_MISMATCH")
            self.assertFalse(dst.exists())
            self.assertTrue(any("pg_catalog.pg_control_system" in sql for sql, _params in pg.queries))
            pg.catalog_empty = True
            with self.assertRaises(updater.UpdateError) as empty:
                updater.sql_catalog_oracle("1", pg=pg)
            self.assertEqual(empty.exception.code, "UPDATE_PRECHECK_FAILED")
        spec, docker, pg = updater.open_world(
            pg_catalog_recorded={"database_oid": 16384, "schema_oid": 2200, "server_address": "10.0.0.8"},
        )
        pg.database_oid = 99
        with tempfile.TemporaryDirectory() as root:
            arm(spec, docker, pg, root)
            with self.assertRaises(updater.UpdateError) as oid:
                updater.rollback_stage_b(spec, root, docker, pg)
            self.assertEqual(oid.exception.code, "PG_IDENTITY_METADATA_MISMATCH")
            self.assertTrue(any("to_regclass" in sql for sql, _params in pg.queries))
            self.assertTrue(any("pg_get_functiondef" in sql for sql, _params in pg.queries))
            self.assertEqual(updater.load_fence(root)["subphase"], "stage_b_mutating")
        spec, docker, pg = updater.open_world(
            pg_catalog_recorded={"functiondef": "CREATE FUNCTION mst2_route_scope_valid(text)"},
        )
        with tempfile.TemporaryDirectory() as root:
            arm(spec, docker, pg, root)
            with self.assertRaises(updater.UpdateError) as body:
                updater.rollback_stage_b(spec, root, docker, pg)
            self.assertEqual(body.exception.code, "PG_IDENTITY_METADATA_MISMATCH")
            self.assertEqual(pg.revokes, [])

    def test_dl113_positive_rebind_is_deferred(self):
        with tempfile.TemporaryDirectory() as root:
            src = Path(root) / "src"
            dst = Path(root) / "dst"
            src.mkdir()
            result = updater.cold_pgdata_rollback(
                src, dst, bridge_recorded="172.18.0.2", bridge_live="172.18.0.2",
                needs_rebind=True, dep_dl_07=True,
                probe={"old": {"target_server_address": True, "pull_never": True}},
                requested="10.0.0.8", expected="10.0.0.8",
            )
            self.assertEqual(result["code"], "DEFER-DL-04")
            self.assertFalse(result["copied"])
            self.assertFalse(dst.exists())
        spec, docker, pg = updater.open_world(needs_rebind=True, dep_dl_07=True)
        with tempfile.TemporaryDirectory() as root:
            arm(spec, docker, pg, root, probe=True)
            with self.assertRaises(updater.UpdateError) as deferred:
                updater.rollback_stage_b(spec, root, docker, pg)
            self.assertEqual(deferred.exception.code, "DEFER-DL-04")
            self.assertEqual(updater.load_fence(root)["subphase"], "stage_b_mutating")
            self.assertEqual(pg.grants, [])
        spec, docker, pg = updater.open_world(physical_binding=True, dep_dl_07=True)
        with tempfile.TemporaryDirectory() as root:
            arm(spec, docker, pg, root, probe=True)
            with self.assertRaises(updater.UpdateError) as physical:
                updater.rollback_stage_b(spec, root, docker, pg)
            self.assertEqual(physical.exception.code, "DEFER-DL-04")
            self.assertEqual(updater.load_fence(root)["subphase"], "stage_b_mutating")

    def test_dl113_physical_recovery_copies_after_drain(self):
        spec, docker, pg = updater.open_world(physical_binding=True, dep_dl_07=True)
        with tempfile.TemporaryDirectory() as root:
            src = Path(root) / "pgdata-src"
            dst = Path(root) / "pgdata-dst"
            src.mkdir()
            (src / "PG_VERSION").write_bytes(b"16\n")
            spec["pgdata_src"] = str(src)
            spec["pgdata_dst"] = str(dst)
            arm(spec, docker, pg, root, probe=True)
            result = updater.rollback_stage_b(spec, root, docker, pg)
            self.assertTrue(result["ran"])
            self.assertEqual((dst / "PG_VERSION").read_bytes(), b"16\n")
            self.assertEqual(updater.tree_hash(dst), updater.tree_hash(src))
            self.assertEqual(updater.load_fence(root)["subphase"], "cleared")

    def test_dl113_rollback_does_not_touch_other_latest(self):
        spec, docker, pg = updater.open_world()
        preserved = "sha256:" + ("d" * 64)
        docker.tags["other/project:latest"] = preserved
        result = updater.rollback_rebind(spec, docker, Path("."), pg)
        self.assertEqual(docker.tags["other/project:latest"], preserved)
        self.assertEqual(result["latest_mutations"], [])
        self.assertFalse(any(updater._latest_argv(argv) for argv in docker.calls))
        with tempfile.TemporaryDirectory() as root:
            arm(spec, docker, pg, root)
            original = docker.run

            def foreign(argv=None, *extra):
                rc, out, err = original(argv, *extra)
                parts = list(argv) if isinstance(argv, (list, tuple)) else [argv]
                if parts and parts[0] == "tag":
                    docker.tags["other/project:latest"] = "sha256:" + ("e" * 64)
                return rc, out, err

            docker.run = foreign
            finished = updater.rollback_stage_b(spec, root, docker, pg)
            self.assertTrue(finished["ran"])
            self.assertEqual(docker.tags["other/project:latest"], "sha256:" + ("e" * 64))
            listed = updater._image_ls_map(docker)
            self.assertEqual(listed["other/project:latest"], "sha256:" + ("e" * 64))
            docker.tags["other/project:latest"] = preserved
            docker.run = original
            pg.grants = []
            arm(spec, docker, pg, root)

            def own_latest(argv=None, *extra):
                rc, out, err = original(argv, *extra)
                parts = list(argv) if isinstance(argv, (list, tuple)) else [argv]
                if parts and parts[0] == "tag" and str(parts[-1]).startswith("mega2-rollback/"):
                    docker.calls.append(["tag", spec["old_image_id"], "mega2/shared:latest"])
                return rc, out, err

            docker.run = own_latest
            with self.assertRaises(updater.UpdateError) as caught:
                updater.rollback_stage_b(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "LATEST_TAG_MUTATED")
            self.assertEqual(updater.load_fence(root)["subphase"], "stage_b_mutating")
            self.assertEqual(pg.grants, [])

    def test_dl113_prepared_xacts_block_before_partial_apply(self):
        spec, docker, pg = updater.open_world()
        pg.prepared = 1
        with tempfile.TemporaryDirectory() as root:
            arm(spec, docker, pg, root)
            with self.assertRaises(updater.UpdateError) as caught:
                updater.rollback_stage_b(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "EXTERNAL_PG_PREPARED_XACTS_PRESENT")
            self.assertEqual(pg.revokes, [])
            self.assertEqual(pg.grants, [])
            self.assertTrue(any("pg_catalog.pg_prepared_xacts" in sql for sql, _params in pg.queries))
            pg.prepared = 0
            pg.catalog_empty = True
            with self.assertRaises(updater.UpdateError) as empty:
                updater.rollback_stage_b(spec, root, docker, pg)
            self.assertEqual(empty.exception.code, "UPDATE_PRECHECK_FAILED")
            self.assertEqual(pg.revokes, [])

    def test_dl113_prepared_xact_during_drain_keeps_fence(self):
        spec, docker, pg = updater.open_world()
        original = pg.execute

        def prepare_during_revoke(sql, params=None):
            if str(sql).startswith("REVOKE CONNECT"):
                pg.prepared = 1
            return original(sql, params)

        pg.execute = prepare_during_revoke
        with tempfile.TemporaryDirectory() as root:
            arm(spec, docker, pg, root)
            with self.assertRaises(updater.UpdateError) as caught:
                updater.rollback_stage_b(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "EXTERNAL_PG_PREPARED_XACTS_PRESENT")
            self.assertEqual(pg.grants, [])
            self.assertEqual(updater.load_fence(root)["subphase"], "stage_b_mutating")
            self.assertGreaterEqual(pg.prepared, 1)

    def test_dl113_cli_stays_closed(self):
        self.assertFalse(updater.UPDATE_CLI_OPEN)
        sh = Path(__file__).resolve().parents[2] / "scripts" / "deploy_local" / "sh_40_ops.sh"
        plain = subprocess.run(["bash", str(sh), "update"], capture_output=True, text=True)
        self.assertNotEqual(plain.returncode, 0)
        self.assertIn("UPDATE_NOT_YET_ENABLED", plain.stdout + plain.stderr)


class ShellEntryPointTests(unittest.TestCase):
    """`sh_40_ops.sh` keeps `update` wired into the updater module."""

    def test_dl113_update_entry_point_dispatches(self):
        sh = Path(__file__).resolve().parents[2] / "scripts" / "deploy_local" / "sh_40_ops.sh"
        checked = subprocess.run(["bash", str(sh), "update", "--check"], capture_output=True, text=True)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertIn("UPDATE_CHECK_READONLY", checked.stdout)
        self.assertNotIn("UPDATE_CHECK_NOT_YET_ENABLED", checked.stdout + checked.stderr)
        self.assertFalse(updater.UPDATE_CLI_OPEN)
        closed = subprocess.run(["bash", str(sh), "update"], capture_output=True, text=True)
        self.assertNotEqual(closed.returncode, 0, closed.stderr)
        self.assertIn("UPDATE_NOT_YET_ENABLED", closed.stdout + closed.stderr)
        self.assertNotIn("UPDATE_DRY_RUN_PREFLIGHT", closed.stdout + closed.stderr)
