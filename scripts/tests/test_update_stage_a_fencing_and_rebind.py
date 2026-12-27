"""DL-108: rollback tag, zero-delta rows and rebind precheck."""
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import updater


def _isolated_update(argv):
    with tempfile.TemporaryDirectory() as raw:
        home = Path(raw)
        os.chmod(home, 0o700)
        env = os.environ.copy()
        env.update({
            "HOME": str(home),
            "TMPDIR": str(home),
            "MEGA2_DEPLOY_DIR": str(home),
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
        def entry(image_id):
            return {"image_id": image_id, "rc": 0, "supported": True, "target_server_address": True,
                    "flags": dict.fromkeys(updater.HELP_FLAGS, True)}

        probe = {"old": entry(updater.OLD_IMAGE), "candidate": entry(updater.CANDIDATE_IMAGE)}
        images = {"old": updater.OLD_IMAGE, "candidate": updater.CANDIDATE_IMAGE}
        self.assertTrue(updater.gc06_stub(probe, "10.0.0.8", "10.0.0.8", images))
        faults = [{"old": probe["old"]}, {"candidate": probe["candidate"]}]
        for side in ("old", "candidate"):
            for change in ({"rc": 1}, {"supported": False}, {"target_server_address": False}, {"image_id": None},
                           {"image_id": "sha256:" + "9" * 64},
                           {"flags": dict(dict.fromkeys(updater.HELP_FLAGS, True), **{"--mode": False})}):
                faults.append(dict(probe, **{side: dict(probe[side], **change)}))
        for fault in faults:
            with self.assertRaises(updater.UpdateError) as unproven:
                updater.gc06_stub(fault, "10.0.0.8", "10.0.0.8", images)
            self.assertEqual(unproven.exception.code, "GC06_UNSUPPORTED")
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
            self.assertTrue(updater.UPDATE_CLI_OPEN)

    def test_dl108_rollback_tag_and_compose_exist_at_the_first_stop(self):
        spec, docker, pg = updater.open_world()
        original = docker.run
        seen = []
        with tempfile.TemporaryDirectory() as root:
            def run(argv=None, *extra):
                if argv[0] in ("stop", "update"):
                    seen.append((docker.tags.get("mega2-rollback/mega2/mega2:tx001"),
                                 (Path(root) / "rollback-compose-tx001.yml").is_file()))
                return original(argv, *extra)

            docker.run = run
            updater.run_stage_a(spec, root, docker, pg)
        self.assertEqual(seen, [(spec["old_image_id"], True)] * 2)

    def test_dl108_cli_stays_closed(self):
        self.assertTrue(updater.UPDATE_CLI_OPEN)
        sh = Path(__file__).resolve().parents[2] / "scripts" / "deploy_local" / "sh_40_ops.sh"
        plain = _isolated_update(["bash", str(sh), "update"])
        self.assertNotEqual(plain.returncode, 0)
        self.assertNotIn("UPDATE_NOT_YET_ENABLED", plain.stdout + plain.stderr)
        self.assertIn("UPDATE_PRECHECK_FAILED", plain.stdout + plain.stderr)


class Dl140Tests(unittest.TestCase):
    def test_dl140_real_positive_rebind_is_deferred(self):
        spec, docker, pg = updater.open_world(needs_rebind=True, dep_dl_07=True)
        with tempfile.TemporaryDirectory() as root:
            updater.record_help_probe(docker, root)
            result = updater.rebind_precheck(spec, docker, root, pg)
            self.assertEqual(result["code"], "DEFER-DL-04")
            self.assertEqual(result["acl_changes"], 0)
            self.assertEqual(result["stops"], 0)
            self.assertEqual(result["fence_writes"], 0)
            self.assertEqual(pg.revokes, [])
            self.assertEqual(updater.stop_count(docker), 0)

    def test_dl140_stage_a_enforces_the_deferral_before_any_change(self):
        spec, docker, pg = updater.open_world(needs_rebind=True, dep_dl_07=True)
        acl = dict(pg.datacl)
        containers = json.dumps(docker.containers, sort_keys=True)
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(updater.UpdateError) as caught:
                updater.run_stage_a(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "DEFER-DL-04")
            log = [" ".join(call) for call in docker.calls]
            tag = "mega2-candidate/mega2/mega2:tx001"
            changing = [line for line in log if line.split()[0] in
                        {"pull", "tag", "rmi", "stop", "start", "update", "rm", "create", "compose", "network"}]
            # The complete operation log: the candidate comes and goes, nothing else.
            self.assertEqual(changing, [
                "pull genedna/mega2@sha256:" + spec["candidate_digest"],
                "tag %s %s" % (spec["candidate_image_id"], tag),
                "rmi " + tag,
            ])
            self.assertFalse(updater.fence_path(root).exists())
            self.assertEqual([path.name for path in Path(root).iterdir() if "compose" in path.name], [])
        self.assertEqual(docker.tags, {})
        self.assertEqual(json.dumps(docker.containers, sort_keys=True), containers)
        self.assertEqual((pg.revokes, pg.grants, pg.terminated), ([], [], []))
        self.assertEqual(pg.datacl, acl)
        self.assertFalse(any(re.match(r"\s*(REVOKE|GRANT|ALTER|SELECT pg_terminate)", sql) for sql, _p in pg.queries))

    def test_dl140_rollback_does_not_touch_latest(self):
        spec, docker, pg = updater.open_world()
        preserved = "sha256:" + ("d" * 64)
        docker.tags["other/project:latest"] = preserved
        with tempfile.TemporaryDirectory() as root:
            updater.arm_rollback(spec, root, docker)
            fence = updater.new_fence(spec)
            fence["subphase"] = "stage_b_mutating"
            fence["orig_managed_db_acl"] = {db: pg.saved_acl[db] for db in spec["managed_dbs"]}
            fence["stage_b_backup"] = updater.capture_stage_b_backup(spec, root, pg)
            updater.write_fence(root, fence)
            updater.rollback_stage_b(spec, root, docker, pg)
            self.assertEqual(docker.tags["other/project:latest"], preserved)
            self.assertFalse(any(argv and str(argv[-1]).endswith(":latest") for argv in docker.calls))

    def test_dl140_negative_matrix_mutates_nothing(self):
        cases = ((False, False), (False, True), (True, False))
        for needs, dep in cases:
            spec, docker, pg = updater.open_world(needs_rebind=needs, dep_dl_07=dep)
            with tempfile.TemporaryDirectory() as root:
                if needs and not dep:
                    docker.help_text = "--pull never\n"
                updater.record_help_probe(docker, root)
                sentinel = Path(root) / "note.txt"
                sentinel.write_text("same", encoding="utf-8")
                before = updater.file_snapshot(root)
                acl = {db: pg.saved_acl[db] for db in spec["managed_dbs"]}
                grants_before = list(pg.grants)
                try:
                    result = updater.rebind_precheck(spec, docker, root, pg)
                except updater.UpdateError as exc:
                    self.assertEqual(exc.code, "MEGA2_IDENTITY_REBIND_UNSUPPORTED")
                    self.assertTrue(needs and not dep)
                else:
                    self.assertFalse(needs and not dep)
                    if needs and dep:
                        self.assertEqual(result["code"], "DEFER-DL-04")
                self.assertEqual(pg.revokes, [])
                self.assertEqual(pg.grants, grants_before)
                for db in spec["managed_dbs"]:
                    self.assertEqual(updater._read_datacl(pg, db), acl[db])
                self.assertEqual(updater.stop_count(docker), 0)
                self.assertEqual(updater.file_snapshot(root), before)

    def test_dl140_interrupt_keeps_same_gen_restore(self):
        spec, docker, pg = updater.open_world(needs_rebind=True, dep_dl_07=True, delta=1, needs_website_db_init_change=True)
        with tempfile.TemporaryDirectory() as root:
            fence = updater.new_fence(spec)
            fence["subphase"] = "stage_b_mutating"
            fence["stop_barrier_started"] = True
            fence["orig_managed_db_acl"] = {db: pg.saved_acl[db] for db in spec["managed_dbs"]}
            fence["stage_b_backup"] = updater.capture_stage_b_backup(spec, root, pg)
            updater.write_fence(root, fence)
            stored = updater.load_fence(root)
            self.assertTrue(updater.same_gen_restore_applies(stored))
            snapshot = updater.recovery_snapshot(stored)
            self.assertEqual(snapshot["old_image_id"], spec["old_image_id"])
            for key in ("services", "pre_stop_services"):
                self.assertEqual([(item["name"], item["image_id"], item["restart_policy"], item["running"])
                                  for item in snapshot[key]], [("mega2", spec["old_image_id"], "unless-stopped", True)])
            result = updater.rollback_stage_b(spec, root, docker, pg)
            self.assertTrue(result["ran"])
            self.assertEqual(docker.containers["mega2"]["image_id"], spec["old_image_id"])

    def test_dl140_refusal_restores_preimage_and_clears_residue(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            original = pg.saved_acl["mega"]
            fence = updater.new_fence(spec)
            fence["orig_managed_db_acl"] = {db: pg.saved_acl[db] for db in spec["managed_dbs"]}
            updater.write_fence(root, fence)
            pg.execute("REVOKE CONNECT ON DATABASE mega FROM mega_app", ["mega"])
            docker.containers["mega2"]["restart_policy"] = "no"
            docker.containers["mega2"]["running"] = False
            (Path(root) / "rollback-compose-tx001.yml").write_text("services: {}\n", encoding="utf-8")
            (Path(root) / "candidate-compose-tx001.yml").write_text("services: {}\n", encoding="utf-8")
            docker.tags["mega2-rollback/mega2/mega2:tx001"] = spec["old_image_id"]
            docker.tags["mega2-candidate/mega2/mega2:tx001"] = spec["candidate_image_id"]
            docker.tags["mega2-rollback/other/api:tx999"] = spec["old_image_id"]
            result = updater.rollback_refusal(spec, root, docker, pg)
            self.assertFalse(result["fence"])
            self.assertEqual(result["transition"], [])
            self.assertEqual(result["datacl"]["mega"], original)
            self.assertTrue(any("GRANT CONNECT" in sql for sql, _params in pg.queries))
            self.assertEqual(docker.containers["mega2"]["restart_policy"], "unless-stopped")
            self.assertTrue(docker.containers["mega2"]["running"])
            self.assertNotIn("mega2-rollback/mega2/mega2:tx001", docker.tags)
            self.assertNotIn("mega2-candidate/mega2/mega2:tx001", docker.tags)
            self.assertIn("mega2-rollback/other/api:tx999", docker.tags)

    def test_dl140_failed_tag_removal_keeps_the_fence_until_a_retry(self):
        def refusal(*args):
            return updater.rollback_refusal(*args)

        def reentry(*args):
            return updater.reenter_update(*args)

        for undo in (refusal, reentry):
            for status in (1, 0):
                spec, docker, pg = updater.open_world()
                with tempfile.TemporaryDirectory() as root:
                    updater.phase_prepared(spec, root, docker)
                    updater.phase_updating_intent(spec, root, docker, pg)
                    tag = "mega2-candidate/mega2/mega2:tx001"
                    docker.tags[tag] = spec["candidate_image_id"]
                    original = docker.run

                    def failing(argv=None, *extra):
                        parts = [*argv, *extra] if isinstance(argv, (list, tuple)) else [argv, *extra]
                        return (status, "", "image is in use") if parts[0] == "rmi" else original(argv, *extra)

                    docker.run = failing
                    with self.assertRaises(updater.UpdateError):
                        undo(spec, root, docker, pg)
                    self.assertTrue(updater.fence_path(root).exists())
                    docker.run = original
                    self.assertFalse(undo(spec, root, docker, pg)["fence"])
                    self.assertNotIn(tag, docker.tags)

    def test_dl140_cli_stays_closed(self):
        self.assertTrue(updater.UPDATE_CLI_OPEN)
        sh = Path(__file__).resolve().parents[2] / "scripts" / "deploy_local" / "sh_40_ops.sh"
        plain = _isolated_update(["bash", str(sh), "update"])
        self.assertNotEqual(plain.returncode, 0)
        self.assertNotIn("UPDATE_NOT_YET_ENABLED", plain.stdout + plain.stderr)
        self.assertIn("UPDATE_PRECHECK_FAILED", plain.stdout + plain.stderr)


class ShellEntryPointTests(unittest.TestCase):
    """`sh_40_ops.sh` keeps `update` wired into the updater module."""

    def test_dl108_update_entry_point_dispatches(self):
        sh = Path(__file__).resolve().parents[2] / "scripts" / "deploy_local" / "sh_40_ops.sh"
        checked = subprocess.run(["bash", str(sh), "update", "--check"], capture_output=True, text=True)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertIn("UPDATE_CHECK_READONLY", checked.stdout)
        self.assertNotIn("UPDATE_CHECK_NOT_YET_ENABLED", checked.stdout + checked.stderr)
        self.assertTrue(updater.UPDATE_CLI_OPEN)
        closed = _isolated_update(["bash", str(sh), "update"])
        self.assertNotEqual(closed.returncode, 0, closed.stderr)
        self.assertNotIn("UPDATE_NOT_YET_ENABLED", closed.stdout + closed.stderr)
        self.assertIn("UPDATE_PRECHECK_FAILED", closed.stdout + closed.stderr)
        self.assertNotIn("UPDATE_DRY_RUN_PREFLIGHT", closed.stdout + closed.stderr)
