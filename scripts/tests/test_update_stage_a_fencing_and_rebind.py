"""DL-108: rollback tag, zero-delta rows and rebind precheck."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import updater


class Dl108Tests(unittest.TestCase):
    def test_dl108_rollback_tag_and_compose_before_stop(self):
        spec, docker, _pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            result = updater.arm_rollback(spec, root, docker)
            events = result["events"]
            self.assertLess(events.index("tag"), events.index("compose"))
            self.assertNotIn("stop", events)
            text = Path(result["compose"]).read_text(encoding="utf-8")
            self.assertEqual(result["rollback_tag"], "mega2-rollback/mega2/mega2:tx001")
            self.assertIn(result["rollback_tag"], text)
            self.assertIn("pull_policy: never", text)
            self.assertNotIn(":latest", text)
            self.assertFalse(any(tag.endswith(":latest") for tag in docker.tags))
            self.assertTrue(any(call[0] == "tag" and call[-1] == result["rollback_tag"] for call in docker.calls))

    def test_dl108_row_one_and_two_bypass_stage_b(self):
        storage = updater.classify_row(updater.base_spec(mode="storage-only", delta=0, needs_mega2_migration=False))
        megaui = updater.classify_row(updater.base_spec(mode="megaui", delta=0, external_mega2_migrator_url=None))
        self.assertEqual(storage["row"], 1)
        self.assertEqual(megaui["row"], 2)
        self.assertTrue(storage["bypass_stage_b"])
        self.assertTrue(megaui["bypass_stage_b"])
        self.assertEqual(storage["restore_entries"], [])
        self.assertEqual(megaui["restore_entries"], [])
        self.assertEqual(updater.data_restore_entries(updater.base_spec(mode="storage-only", delta=0)), [])

    def test_dl108_rebind_without_dep_dl_07_is_unsupported(self):
        spec, docker, pg = updater.open_world(needs_rebind=True, dep_dl_07=False)
        with tempfile.TemporaryDirectory() as root:
            docker.help_text = "--pull never\n"
            updater.record_help_probe(docker, root)
            before_stops = updater.stop_count(docker)
            with self.assertRaises(updater.UpdateError) as caught:
                updater.rebind_precheck(spec, docker, root, pg)
            self.assertEqual(caught.exception.code, "MEGA2_IDENTITY_REBIND_UNSUPPORTED")
            self.assertEqual(updater.stop_count(docker), before_stops)
            self.assertEqual(pg.revokes, [])
            self.assertTrue(updater.fence_path(root).exists())

    def test_dl108_stage_a_reads_fence_help_probe_only(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            probe = updater.record_help_probe(docker, root)
            spec["help_probe"] = {"old": {"target_server_address": False}}
            before_stops = updater.stop_count(docker)
            result = updater.rebind_precheck(spec, docker, root, pg)
            self.assertEqual(result["new_calls"], 0)
            self.assertEqual(updater.stop_count(docker), before_stops)
            self.assertEqual(result["capabilities"], probe)
            self.assertEqual(result["code"], "OK")
            self.assertTrue(any("pg_catalog.pg_control_system" in sql for sql, _params in pg.queries))

    def test_dl108_missing_fence_probe_fails_closed(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(updater.UpdateError) as caught:
                updater.rebind_precheck(spec, docker, root, pg)
            self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")

    def test_dl108_gc06_stub_validates_target(self):
        probe = {"old": {"target_server_address": True, "pull_never": True}}
        self.assertTrue(updater.gc06_stub(probe, "10.0.0.8", "10.0.0.8"))
        with self.assertRaises(updater.UpdateError) as mismatch:
            updater.gc06_stub(probe, "10.9.9.9", "10.0.0.8")
        self.assertEqual(mismatch.exception.code, "GC06_TARGET_MISMATCH")
        with self.assertRaises(updater.UpdateError) as missing:
            updater.gc06_stub({"old": {"target_server_address": False}}, "10.0.0.8", "10.0.0.8")
        self.assertEqual(missing.exception.code, "GC06_UNSUPPORTED")

    def test_dl108_sql_catalog_oracle_detects_mismatch(self):
        _spec, _docker, pg = updater.open_world()
        self.assertTrue(updater.sql_catalog_oracle("1", pg=pg))
        pg.system_identifier = "2"
        with self.assertRaises(updater.UpdateError) as caught:
            updater.sql_catalog_oracle("1", pg=pg)
        self.assertEqual(caught.exception.code, "PG_IDENTITY_METADATA_MISMATCH")
        pg.catalog_empty = True
        with self.assertRaises(updater.UpdateError) as empty:
            updater.sql_catalog_oracle("1", pg=pg)
        self.assertEqual(empty.exception.code, "UPDATE_PRECHECK_FAILED")

    def test_dl108_stage_a_arms_rollback_before_fencing_stop(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            result = updater.run_stage_a(spec, root, docker, pg)
            events = result["rollback"]["events"]
            self.assertLess(events.index("tag"), events.index("compose"))
            self.assertNotIn("stop", events)
            trace = result["fencing"]["events"]
            self.assertLess(trace.index("revoke"), trace.index("stop"))
            self.assertLess(trace.index("stop"), trace.index("inspect"))
            self.assertEqual(result["rebind"]["code"], "OK")
            self.assertEqual(result["row"]["row"], 2)
            self.assertFalse(updater.UPDATE_CLI_OPEN)

    def test_dl108_cli_stays_closed(self):
        self.assertFalse(updater.UPDATE_CLI_OPEN)
        sh = Path(__file__).resolve().parents[2] / "scripts" / "deploy_local" / "sh_40_ops.sh"
        plain = subprocess.run(["bash", str(sh), "update"], capture_output=True, text=True)
        self.assertNotEqual(plain.returncode, 0)
        self.assertIn("UPDATE_NOT_YET_ENABLED", plain.stdout + plain.stderr)


class ShellEntryPointTests(unittest.TestCase):
    """`sh_40_ops.sh` keeps `update` wired into the updater module."""

    def test_dl108_update_entry_point_dispatches(self):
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
