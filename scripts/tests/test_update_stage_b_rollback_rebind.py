"""DL-113/DL-141: cold rollback, identity rebind and pin reset."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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
    fence["stage_b_backup"] = updater.capture_stage_b_backup(spec, root, pg)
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

    def test_dl113_damaged_cold_copy_is_refused(self):
        real = updater.shutil.copytree

        def damaged(src, dst, *args, **kwargs):
            real(src, dst, *args, **kwargs)
            (Path(dst) / "PG_VERSION").write_bytes(b"17\n")

        with tempfile.TemporaryDirectory() as root:
            src = Path(root) / "src"
            src.mkdir()
            (src / "PG_VERSION").write_bytes(b"16\n")
            with mock.patch.object(updater.shutil, "copytree", side_effect=damaged):
                with self.assertRaises(updater.UpdateError) as caught:
                    updater.cold_pgdata_rollback(src, Path(root) / "dst", bridge_recorded="a", bridge_live="a")
            self.assertEqual(caught.exception.message, "cold copy is not byte-identical")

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
        self.assertTrue(updater.UPDATE_CLI_OPEN)
        sh = Path(__file__).resolve().parents[2] / "scripts" / "deploy_local" / "sh_40_ops.sh"
        plain = _isolated_update(["bash", str(sh), "update"])
        self.assertNotEqual(plain.returncode, 0)
        self.assertNotIn("UPDATE_NOT_YET_ENABLED", plain.stdout + plain.stderr)
        self.assertIn("UPDATE_PRECHECK_FAILED", plain.stdout + plain.stderr)


class ShellEntryPointTests(unittest.TestCase):
    """`sh_40_ops.sh` keeps `update` wired into the updater module."""

    def test_dl113_update_entry_point_dispatches(self):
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

    def test_dl141_update_entry_point_dispatches(self):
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


OTHER_OLD = "sha256:" + ("f" * 64)


def write_manifest(root, pinned=None):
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
        "pinned_images": pinned or {},
    }
    path = Path(root) / "deployment-manifest.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    os.chmod(path, 0o600)
    return path


class Dl141Tests(unittest.TestCase):
    def _world(self):
        web = updater.make_container("web", running=False, restart_policy="on-failure", image_id=OTHER_OLD)
        web["was_running"] = False
        web["old_image_id"] = OTHER_OLD
        mega = updater.make_container("mega2", running=True)
        mega["was_running"] = True
        spec, docker, pg = updater.open_world(services=[mega, web])
        docker.seed(spec)
        docker.images.add(OTHER_OLD)
        docker.containers["mega2"]["restart_policy"] = "no"
        docker.containers["mega2"]["running"] = False
        docker.containers["web"]["restart_policy"] = "no"
        docker.containers["web"]["running"] = False
        root = tempfile.TemporaryDirectory()
        write_manifest(root.name, pinned={
            "postgres": {"image_id": "sha256:" + ("c" * 64), "image_ref": "postgres:16", "repo_digests": []},
        })
        fence = updater.new_fence(spec)
        fence["subphase"] = "cleared"
        fence["pre_stop_services"] = [
            {"name": "mega2", "restart_policy": "unless-stopped", "was_running": True, "running": True, "old_image_id": spec["old_image_id"]},
            {"name": "web", "restart_policy": "on-failure", "was_running": False, "running": False, "old_image_id": OTHER_OLD},
        ]
        fence["services"] = [
            {"name": "mega2", "restart_policy": "no", "running": False, "old_image_id": spec["old_image_id"]},
            {"name": "web", "restart_policy": "no", "running": False, "old_image_id": OTHER_OLD},
        ]
        updater.write_fence(root.name, fence)
        (Path(root.name) / "rollback-compose-tx001.yml").write_text("services: {}\n", encoding="utf-8")
        (Path(root.name) / "candidate-compose-tx001.yml").write_text("services: {}\n", encoding="utf-8")
        docker.tags["mega2-rollback/mega2/mega2:tx001"] = spec["old_image_id"]
        docker.tags["mega2-candidate/mega2/web:tx001"] = spec["candidate_image_id"]
        docker.tags["mega2-rollback/other/web:tx999"] = OTHER_OLD
        docker.tags["other/project:latest"] = "sha256:" + ("d" * 64)
        pg.writers = ["mega_app", "unrelated_role"]
        return spec, docker, pg, root

    def test_dl141_pin_file_rewritten_to_old_images(self):
        spec, docker, pg, root = self._world()
        self.addCleanup(root.cleanup)
        result = updater.finalize_rollback(spec, root.name, docker, pg)
        text = (Path(root.name) / "pinned-images-override.yml").read_text(encoding="utf-8")
        self.assertIn(spec["old_image_id"], text)
        self.assertIn(OTHER_OLD, text)
        self.assertIn("pull_policy: never", text)
        self.assertNotIn(":latest", text)
        self.assertEqual(result["pinned"]["mega2"]["image_id"], spec["old_image_id"])
        self.assertEqual(result["pinned"]["web"]["image_id"], OTHER_OLD)
        self.assertFalse((Path(root.name) / "pinned-images-override.yml.tmp").exists())

    def test_dl141_transition_residue_cleared(self):
        spec, docker, pg, root = self._world()
        self.addCleanup(root.cleanup)
        result = updater.finalize_rollback(spec, root.name, docker, pg)
        self.assertEqual(result["residue"], [])
        self.assertEqual(updater.transition_residue(root.name, docker, spec), [])
        self.assertTrue((Path(root.name) / "pinned-images-override.yml").is_file())
        self.assertFalse(updater.fence_path(root.name).exists())
        self.assertFalse((Path(root.name) / "rollback-compose-tx001.yml").exists())
        self.assertFalse((Path(root.name) / "candidate-compose-tx001.yml").exists())
        self.assertIn("mega2-rollback/other/web:tx999", docker.tags)
        self.assertEqual(docker.tags["other/project:latest"], "sha256:" + ("d" * 64))

    def test_dl141_restart_policy_restored(self):
        spec, docker, pg, root = self._world()
        self.addCleanup(root.cleanup)
        updater.finalize_rollback(spec, root.name, docker, pg)
        self.assertEqual(docker.containers["mega2"]["restart_policy"], "unless-stopped")
        self.assertEqual(docker.containers["web"]["restart_policy"], "on-failure")

    def test_dl141_only_running_services_restarted(self):
        spec, docker, pg, root = self._world()
        self.addCleanup(root.cleanup)
        updater.finalize_rollback(spec, root.name, docker, pg)
        started = [argv[-1] for argv in docker.calls if argv and argv[0] == "start"]
        self.assertEqual(started, ["mega2"])
        self.assertTrue(docker.containers["mega2"]["running"])
        self.assertFalse(docker.containers["web"]["running"])

    def test_dl141_current_and_manifest_point_at_old_image(self):
        spec, docker, pg, root = self._world()
        self.addCleanup(root.cleanup)
        from deploy_local.py import manifest
        result = updater.finalize_rollback(spec, root.name, docker, pg)
        self.assertEqual(result["current"]["mega2"], spec["old_image_id"])
        self.assertEqual(result["current"]["web"], OTHER_OLD)
        listed = updater._image_ls_map(docker)
        self.assertEqual(listed["mega2-active/mega2/mega2:current"], spec["old_image_id"])
        self.assertEqual(listed["mega2-active/mega2/web:current"], OTHER_OLD)
        self.assertEqual(listed["other/project:latest"], "sha256:" + ("d" * 64))
        document = json.loads((Path(root.name) / "deployment-manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(document["pinned_images"]["mega2"]["image_id"], spec["old_image_id"])
        self.assertEqual(document["pinned_images"]["web"]["image_id"], OTHER_OLD)
        self.assertEqual(document["pinned_images"]["postgres"]["image_ref"], "postgres:16")
        self.assertEqual(document["generation"], 3)
        docker.tags["mega2-active/mega2/postgres:current"] = "sha256:" + ("c" * 64)
        plan = manifest.plan_pull_policy(
            "always",
            document,
            {name: pin["image_ref"] for name, pin in document["pinned_images"].items()},
            project="mega2",
            authority_root=root.name,
            docker=docker,
        )
        self.assertEqual(plan["cli_pull"], "never")

    def test_dl141_sessions_terminated_and_writers_zero(self):
        spec, docker, pg, root = self._world()
        self.addCleanup(root.cleanup)
        self.assertIn("mega_app", pg.writers)
        result = updater.finalize_rollback(spec, root.name, docker, pg)
        self.assertNotIn("mega_app", pg.writers)
        self.assertIn("unrelated_role", pg.writers)
        self.assertEqual(result["writers"], 0)
        self.assertIn("mega_app", pg.terminated)
        self.assertNotIn("unrelated_role", pg.terminated)
        self.assertTrue(any("pg_catalog.pg_stat_activity" in sql for sql, _params in pg.queries))
        self.assertFalse(any("WHERE managed" in sql for sql, _params in pg.queries))

    def test_dl141_real_fencing_snapshot_restores_policy(self):
        web = updater.make_container("web", running=False, restart_policy="on-failure", image_id=OTHER_OLD)
        web["was_running"] = False
        web["old_image_id"] = OTHER_OLD
        spec, docker, pg = updater.open_world(
            services=[updater.make_container("mega2", running=True), web],
            evidence="stamp_drift",
            website_evidence="stamp_drift",
            migrator_supported=True,
        )
        docker.seed(spec)
        docker.images.add(OTHER_OLD)
        with tempfile.TemporaryDirectory() as root:
            write_manifest(root)
            updater.run_stage_a(spec, root, docker, pg)
            fence = updater.load_fence(root)
            self.assertEqual(fence["pre_stop_services"][0]["restart_policy"], "unless-stopped")
            fence["subphase"] = "stage_b_mutating"
            fence["orig_managed_db_acl"] = {db: pg.saved_acl[db] for db in spec["managed_dbs"]}
            fence["stage_b_backup"] = updater.capture_stage_b_backup(spec, root, pg)
            updater.write_fence(root, fence)
            updater.rollback_stage_b(spec, root, docker, pg)
            result = updater.finalize_rollback(spec, root, docker, pg)
            self.assertEqual(docker.containers["mega2"]["restart_policy"], "unless-stopped")
            self.assertEqual(result["pinned"]["web"]["image_id"], OTHER_OLD)
            self.assertEqual(result["residue"], [])

    def test_dl141_failed_start_keeps_fence(self):
        spec, docker, pg, root = self._world()
        self.addCleanup(root.cleanup)
        original = docker.run

        def fail_start(argv=None, *extra):
            parts = list(argv or []) + list(extra)
            if parts and parts[0] == "start":
                docker.calls.append([str(part) for part in parts])
                return 1, "", "start failed"
            return original(argv, *extra)

        docker.run = fail_start
        with self.assertRaises(updater.UpdateError):
            updater.finalize_rollback(spec, root.name, docker, pg)
        self.assertTrue(updater.fence_path(root.name).exists())
        self.assertFalse(docker.containers["mega2"]["running"])

    def test_dl141_cleanup_failure_keeps_fence(self):
        spec, docker, pg, root = self._world()
        self.addCleanup(root.cleanup)
        original = docker.run

        def fail_rmi(argv=None, *extra):
            parts = list(argv or []) + list(extra)
            if parts and parts[0] == "rmi":
                docker.calls.append([str(part) for part in parts])
                return 1, "", "busy"
            return original(argv, *extra)

        docker.run = fail_rmi
        with self.assertRaises(updater.UpdateError):
            updater.finalize_rollback(spec, root.name, docker, pg)
        self.assertTrue(updater.fence_path(root.name).exists())
        docker.run = original
        result = updater.finalize_rollback(spec, root.name, docker, pg)
        self.assertEqual(result["residue"], [])
        self.assertFalse(updater.fence_path(root.name).exists())

    def test_dl141_cli_stays_closed(self):
        self.assertTrue(updater.UPDATE_CLI_OPEN)
        sh = Path(__file__).resolve().parents[2] / "scripts" / "deploy_local" / "sh_40_ops.sh"
        plain = _isolated_update(["bash", str(sh), "update"])
        self.assertNotEqual(plain.returncode, 0)
        self.assertNotIn("UPDATE_NOT_YET_ENABLED", plain.stdout + plain.stderr)
        self.assertIn("UPDATE_PRECHECK_FAILED", plain.stdout + plain.stderr)
