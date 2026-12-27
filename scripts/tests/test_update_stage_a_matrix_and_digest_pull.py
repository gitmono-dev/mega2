"""DL-90: monotonic update phases through the fencing barrier."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import updater


def _allow_authority():
    info = {"allowed": True, "error": None, "v1_ready": True}
    return mock.patch.object(
        updater._manifest(),
        "inspect_local_write_authority",
        return_value=info,
    )


class Dl90Tests(unittest.TestCase):
    def test_dl90_prepared_writes_fence_with_eleven_fields_and_zero_tags(self):
        spec, docker, _pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            result = updater.phase_prepared(spec, root, docker)
            fence = updater.load_fence(root)
            self.assertEqual(fence["subphase"], "prepared")
            self.assertEqual(fence["schema"], "mega2.update-fence-state.v1")
            self.assertEqual(tuple(fence["services"][0]), updater.SERVICE_FIELDS)
            self.assertEqual(result["stops"], 0)
            self.assertEqual(result["tags"], [])
            self.assertEqual(result["mode"], "0o600")
            self.assertEqual(updater.fence_path(root).parent.stat().st_mode & 0o777, 0o700)
            self.assertEqual(docker.tags, {})
            self.assertTrue(docker.containers["mega2"]["running"])
            self.assertEqual(docker.containers["mega2"]["restart_policy"], "unless-stopped")

    def test_dl90_prepared_crash_reentry_residue_is_zero(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            updater.phase_prepared(spec, root, docker)
            self.assertTrue(updater.fence_path(root).exists())
            result = updater.reenter_update(spec, root, docker, pg)
            residue = int(result["fence"]) + result["stops"] + result["intent"] + len(result["tags"])
            self.assertEqual(residue, 0)
            self.assertFalse(updater.fence_path(root).exists())
            self.assertTrue(docker.containers["mega2"]["running"])

    def test_dl90_updating_intent_records_acl_intent_before_revoke(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            updater.phase_prepared(spec, root, docker)
            result = updater.phase_updating_intent(spec, root, docker, pg)
            fence = updater.load_fence(root)
            self.assertTrue(fence["acl_revert_intent"])
            self.assertFalse(fence["stop_barrier_started"])
            self.assertEqual(fence["subphase"], "updating_intent")
            self.assertEqual(set(fence["orig_managed_db_acl"]), set(spec["managed_dbs"]))
            self.assertIn("orig_role_connlimits", fence)
            self.assertEqual(result["revokes"], [])
            self.assertEqual(result["stops"], 0)
            self.assertEqual(result["tags"], [])
            self.assertEqual(result["compose"], [])
            self.assertEqual(pg.revokes, [])
            self.assertTrue(any("pg_database" in sql for sql, _params in pg.queries))
            self.assertTrue(any("pg_class" in sql and "current_database()" in sql for sql, _params in pg.queries))
            self.assertTrue(docker.containers["mega2"]["running"])

    def test_dl90_updating_intent_crash_reentry_restores_and_clears_residue(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            Path(root, "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
            updater.phase_prepared(spec, root, docker)
            updater.phase_updating_intent(spec, root, docker, pg)
            saved = dict(pg.datacl)
            updater.disturb_acl(pg, spec)
            result = updater.reenter_update(spec, root, docker, pg)
            residue = int(result["fence"]) + result["stops"] + result["intent"] + len(result["tags"]) + len(result["compose"])
            self.assertEqual(residue, 0)
            self.assertEqual(pg.datacl, saved)
            self.assertEqual(pg.revokes, [])
            self.assertTrue(Path(root, "docker-compose.yml").exists())
            self.assertFalse(updater.fence_path(root).exists())

    def test_dl90_crash_after_intent_before_fencing_restores_exact_acl(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            updater.phase_prepared(spec, root, docker)
            updater.phase_updating_intent(spec, root, docker, pg)
            saved = dict(pg.datacl)
            postgres = pg.postgres_acl
            updater.disturb_acl(pg, spec)
            self.assertNotEqual(pg.datacl["mega"], saved["mega"])
            recovered = updater.recover_acl(root, pg, spec)
            self.assertEqual(recovered["unrestored"], 0)
            self.assertEqual(pg.datacl, saved)
            self.assertEqual(pg.postgres_acl, postgres)
            self.assertEqual(updater.load_fence(root)["subphase"], "updating_intent")
            self.assertFalse(any(sql.startswith("GRANT CONNECT") and "PUBLIC" in sql for sql, _params in pg.queries))

    def test_dl90_crash_before_stop_barrier_restores_acl(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            updater.phase_prepared(spec, root, docker)
            updater.phase_updating_intent(spec, root, docker, pg)
            fence = updater.load_fence(root)
            self.assertTrue(fence["acl_revert_intent"])
            self.assertFalse(fence["stop_barrier_started"])
            saved = dict(pg.datacl)
            updater.disturb_acl(pg, spec)
            recovered = updater.recover_acl(root, pg, spec)
            self.assertEqual(recovered["unrestored"], 0)
            self.assertEqual(pg.datacl, saved)
            self.assertEqual(pg.postgres_acl_writes, 0)

    def test_dl90_interrupted_stop_stays_updating_intent_and_reentry_restores_preimage(self):
        spec, docker, pg = updater.open_world()
        spec["services"].append(updater.make_container("second"))
        docker.seed(updater.base_spec(services=[updater.make_container("second")]))
        with tempfile.TemporaryDirectory() as root:
            updater.phase_prepared(spec, root, docker)
            updater.phase_updating_intent(spec, root, docker, pg)
            saved = dict(pg.datacl)
            preimage = json.loads(json.dumps(updater.load_fence(root)["services"]))
            del docker.containers["second"]
            with self.assertRaises(updater.UpdateError):
                updater.phase_fencing(spec, root, docker, pg)
            fence = updater.load_fence(root)
            self.assertEqual(fence["subphase"], "updating_intent")
            self.assertTrue(fence["stop_barrier_started"])
            self.assertTrue(pg.host_15433)
            self.assertTrue(pg.rustfs_writable)
            self.assertFalse(docker.containers["mega2"]["running"])
            docker.containers["second"] = updater.make_container("second")
            result = updater.reenter_update(spec, root, docker, pg)
            self.assertEqual(result["fence"], False)
            self.assertEqual(pg.datacl, saved)
            self.assertTrue(docker.containers["mega2"]["running"])
            self.assertEqual(docker.containers["mega2"]["restart_policy"], preimage[0]["restart_policy"])
            self.assertTrue(pg.host_15433)
            self.assertTrue(pg.rustfs_writable)

    def test_dl90_failed_inspect_does_not_publish_fencing(self):
        spec, docker, pg = updater.open_world()
        docker.inspect_lie = True
        with tempfile.TemporaryDirectory() as root:
            updater.phase_prepared(spec, root, docker)
            updater.phase_updating_intent(spec, root, docker, pg)
            with self.assertRaises(updater.UpdateError):
                updater.phase_fencing(spec, root, docker, pg)
            self.assertEqual(updater.load_fence(root)["subphase"], "updating_intent")
            self.assertTrue(pg.host_15433)
            self.assertTrue(any(call and call[0] == "inspect" for call in docker.calls))

    def test_dl90_close_failure_does_not_publish_fencing(self):
        spec, docker, pg = updater.open_world()
        pg.fail_close = True
        with tempfile.TemporaryDirectory() as root:
            updater.phase_prepared(spec, root, docker)
            updater.phase_updating_intent(spec, root, docker, pg)
            with self.assertRaises(updater.UpdateError):
                updater.phase_fencing(spec, root, docker, pg)
            fence = updater.load_fence(root)
            self.assertEqual(fence["subphase"], "updating_intent")
            self.assertTrue(pg.host_15433)
            self.assertTrue(pg.rustfs_writable)

    def test_dl90_fencing_closes_barriers_before_marker(self):
        spec, docker, pg = updater.open_world()
        ghost = updater.make_container("ghost", existed=False)
        spec["services"].append(ghost)
        docker.containers["ghost"] = ghost
        saved_b = pg.datacl["B"]
        with tempfile.TemporaryDirectory() as root:
            updater.phase_prepared(spec, root, docker)
            updater.phase_updating_intent(spec, root, docker, pg)
            result = updater.phase_fencing(spec, root, docker, pg)
            events = result["events"]
            self.assertLess(events.index("revoke"), events.index("stop"))
            self.assertLess(events.index("stop"), events.index("inspect"))
            self.assertLess(events.index("inspect"), events.index("terminate"))
            self.assertLess(events.index("terminate"), events.index("close"))
            self.assertLess(events.index("close"), events.index("marker"))
            fence = updater.load_fence(root)
            self.assertEqual(fence["subphase"], "fencing_services_and_db")
            self.assertTrue(fence["stop_barrier_started"])
            self.assertEqual(result["writers"], 0)
            self.assertEqual(pg.writer_count(spec["managed_dbs"], spec["managed_roles"]), 0)
            self.assertFalse(pg.host_15433)
            self.assertFalse(pg.rustfs_writable)
            self.assertFalse(docker.containers["mega2"]["running"])
            self.assertEqual(docker.containers["mega2"]["restart_policy"], "no")
            self.assertTrue(docker.containers["ghost"]["running"])
            self.assertEqual(result["production_restores"], 0)
            self.assertEqual(pg.datacl["B"], saved_b)
            self.assertTrue(any("FROM PUBLIC" in sql and "mega_app" in sql for sql, _params in pg.queries if "REVOKE CONNECT" in sql))
            self.assertTrue(any("pg_catalog.pg_stat_activity" in sql and "usename = ANY" in sql for sql, _params in pg.queries))
            self.assertFalse(pg.can_connect("mega_app", "mega"))
            self.assertTrue(pg.can_connect("mega_admin", "mega"))

    def test_dl90_control_role_stays_connected_and_database_b_stays_writable(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            updater.phase_prepared(spec, root, docker)
            updater.phase_updating_intent(spec, root, docker, pg)
            updater.phase_fencing(spec, root, docker, pg)
            self.assertTrue(pg.can_connect("mega_admin", "mega"))
            self.assertTrue(pg.can_connect("migrator", "megaui"))
            self.assertFalse(pg.can_connect("mega_app", "mega"))
            self.assertNotIn("B", pg.revokes)
            self.assertTrue(pg.db_b_writable)
            self.assertTrue(pg.can_connect("app", "B"))
            control_sessions = [item for item in pg.sessions if item["usename"] == "mega_admin"]
            self.assertTrue(control_sessions)
            self.assertEqual(pg.b_mutations, 0)

    def test_dl90_empty_managed_roles_refuse_before_revoke(self):
        spec, docker, pg = updater.open_world()
        spec["managed_roles"] = []
        with tempfile.TemporaryDirectory() as root:
            updater.phase_prepared(spec, root, docker)
            updater.phase_updating_intent(spec, root, docker, pg)
            with self.assertRaises(updater.UpdateError):
                updater.phase_fencing(spec, root, docker, pg)
            self.assertEqual(updater.load_fence(root)["subphase"], "updating_intent")
            self.assertTrue(pg.host_15433)
            self.assertEqual(pg.revokes, [])

    def test_dl90_fencing_without_intent_or_matching_tx_is_refused(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(updater.UpdateError):
                updater.phase_fencing(spec, root, docker, pg)
            self.assertEqual(pg.revokes, [])
            updater.phase_prepared(spec, root, docker)
            updater.phase_updating_intent(spec, root, docker, pg)
            before = updater.fence_path(root).read_bytes()
            other = dict(spec)
            other["tx_id"] = "other"
            with self.assertRaises(updater.UpdateError):
                updater.phase_fencing(other, root, docker, pg)
            self.assertEqual(updater.fence_path(root).read_bytes(), before)
            self.assertEqual(pg.revokes, [])

    def test_dl90_persist_failure_refuses_revoke(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            updater.phase_prepared(spec, root, docker)
            with mock.patch.object(updater.os, "fsync", side_effect=OSError("disk")):
                with self.assertRaises(updater.UpdateError) as caught:
                    updater.phase_updating_intent(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "FENCE_PERSIST_FAILED")
            self.assertEqual(pg.revokes, [])
            self.assertEqual(updater.load_fence(root)["subphase"], "prepared")

    def test_dl90_incomplete_preimage_refuses_recovery(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            updater.phase_prepared(spec, root, docker)
            updater.phase_updating_intent(spec, root, docker, pg)
            fence = updater.load_fence(root)
            fence["orig_managed_db_acl"] = {"mega": fence["orig_managed_db_acl"]["mega"]}
            updater.write_fence(root, fence)
            updater.disturb_acl(pg, spec)
            with self.assertRaises(updater.UpdateError):
                updater.recover_acl(root, pg, spec)
            with self.assertRaises(updater.UpdateError):
                updater.phase_fencing(spec, root, docker, pg)
            self.assertEqual(pg.revokes, [])
            self.assertEqual(updater.load_fence(root)["subphase"], "updating_intent")

    def test_dl90_failed_acl_replay_is_counted_unrestored(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            updater.phase_prepared(spec, root, docker)
            updater.phase_updating_intent(spec, root, docker, pg)
            updater.disturb_acl(pg, spec)
            pg.restore_noop = True
            with self.assertRaises(updater.UpdateError):
                updater.recover_acl(root, pg, spec)
            self.assertEqual(pg.datacl["mega"], "{worker=c/mega_admin}")

    def test_dl90_phases_are_monotonic(self):
        walked = updater.advance_phases(list(updater.PHASES))
        self.assertEqual(tuple(walked), updater.PHASES)
        with self.assertRaises(updater.UpdateError) as caught:
            updater.advance_phases(["writes-open", "prepared"])
        self.assertEqual(caught.exception.code, "PHASE_REGRESSION")

    def test_dl90_empty_catalog_fails_closed(self):
        spec, docker, pg = updater.open_world()
        pg.catalog_empty = True
        with tempfile.TemporaryDirectory() as root:
            updater.phase_prepared(spec, root, docker)
            with self.assertRaises(updater.UpdateError):
                updater.phase_updating_intent(spec, root, docker, pg)
            self.assertEqual(pg.revokes, [])
            self.assertEqual(updater.load_fence(root)["subphase"], "prepared")

    def test_dl90_precheck_contract_and_dl21_guards_remain(self):
        spec, docker, pg = updater.open_world()
        report = updater.precheck_runtime(spec, docker, pg)
        self.assertIn("preimage", report)
        self.assertEqual(report["preimage"]["orig_managed_db_acl"]["mega"], pg.datacl["mega"])
        self.assertTrue(updater.UPDATE_CHECK_OPEN)
        self.assertFalse(updater.UPDATE_CLI_OPEN)
        with tempfile.TemporaryDirectory() as root:
            Path(root, "backup-fence-state.json").write_text("{}", encoding="utf-8")
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "RESIDUAL_FENCE_STATE")
        pg.signal_backend = False
        with tempfile.TemporaryDirectory() as root:
            with _allow_authority():
                with self.assertRaises(updater.UpdateError) as caught:
                    updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_UNPROVABLE")
        spec, docker, pg = updater.open_world()
        spec["managed_roles"] = ["mega_app", "mega_admin"]
        with tempfile.TemporaryDirectory() as root:
            with _allow_authority():
                with self.assertRaises(updater.UpdateError) as caught:
                    updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
        self.assertEqual(updater.pairing_for(updater.base_spec(release_evidence=[]))["status"], "unpaired")

    def test_dl90_cli_stays_closed(self):
        self.assertFalse(updater.UPDATE_CLI_OPEN)
        self.assertTrue(updater.UPDATE_CHECK_OPEN)
        sh = Path(__file__).resolve().parents[2] / "scripts" / "deploy_local" / "sh_40_ops.sh"
        plain = subprocess.run(["bash", str(sh), "update"], capture_output=True, text=True)
        self.assertNotEqual(plain.returncode, 0)
        self.assertIn("UPDATE_NOT_YET_ENABLED", plain.stdout + plain.stderr)


class ShellEntryPointTests(unittest.TestCase):
    """`sh_40_ops.sh` keeps `update` wired into the updater module."""

    def test_dl90_update_entry_point_dispatches(self):
        sh = Path(__file__).resolve().parents[2] / "scripts" / "deploy_local" / "sh_40_ops.sh"
        checked = subprocess.run(["bash", str(sh), "update", "--check"], capture_output=True, text=True)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertIn("UPDATE_CHECK_READONLY", checked.stdout)
        self.assertNotIn("UPDATE_CHECK_NOT_YET_ENABLED", checked.stdout + checked.stderr)
        self.assertFalse(updater.UPDATE_CLI_OPEN)
        plain = subprocess.run(["bash", str(sh), "update"], capture_output=True, text=True)
        self.assertNotEqual(plain.returncode, 0, plain.stderr)
        self.assertIn("UPDATE_NOT_YET_ENABLED", plain.stdout + plain.stderr)
