"""DL-49: five-step same-generation Stage B rollback."""
import copy
import json
import os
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


OTHER_OLD = "sha256:" + ("f" * 64)


def write_manifest(root, **overrides):
    document = {
        "schema_version": 1,
        "deployment_id": "dep-fixture",
        "project": "mega2",
        "authority_root": "fixture-root",
        "manifest_version": 1,
        "generation": 3,
        "authority_tx_id": 0,
        "challenge_state": "clean",
        "active_grant": None,
        "pinned_images": {},
    }
    document.update(overrides)
    path = Path(root) / "deployment-manifest.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def arm(spec, docker, pg, root, helpers=()):
    fence = updater.new_fence(spec)
    fence["subphase"] = "stage_b_mutating"
    fence["stage_b_helpers"] = list(helpers)
    fence["orig_managed_db_acl"] = {db: pg.saved_acl[db] for db in spec["managed_dbs"]}
    pg.role_settings = {
        "mega": [{"role": 0, "config": ["statement_timeout=5s", "search_path=\"$user\", public"]},
                 {"role": 12, "config": ["work_mem=8MB"]}],
        "megaui": [],
    }
    fence["orig_managed_db_settings"] = copy.deepcopy(pg.role_settings)
    fence["orig_role_connlimits"] = {role: pg.role_connlimits.get(role, -1) for role in ("mega_app", "mega_admin", "migrator")}
    fence["stage_b_backup"] = updater.capture_stage_b_backup(spec, root, pg)
    fence["old_image_id"] = spec["old_image_id"]
    fence["services"] = [updater.snapshot_service(svc) for svc in spec["services"]]
    updater.write_fence(root, fence)
    for name in helpers:
        docker.containers[name] = updater.make_container(name)
    for db in spec["managed_dbs"]:
        pg.execute('REVOKE CONNECT ON DATABASE "%s" FROM PUBLIC, "mega_app"' % db)
    pg.writers = ["mega_app"]
    # What a half-finished Stage B leaves behind: new schema, changed and lost rows.
    pg.outbox = [("mutated",)]
    pg.schemas["mega"] = ["items", "half_migrated"]
    pg.table_rows["mega"] = {"items": [[1, "rewritten"]], "half_migrated": [[7]]}
    pg.table_rows["megaui"] = {"pages": []}
    pg.role_settings["mega"] = [{"role": 0, "config": ["work_mem=64MB"]}]
    pg.role_connlimits["mega_app"] = 0
    for svc in spec["services"]:
        if svc["name"] in docker.containers:
            docker.containers[svc["name"]]["image_id"] = spec["candidate_image_id"]
            docker.containers[svc["name"]]["Image"] = spec["candidate_image_id"]
            docker.images.add(spec["candidate_image_id"])


class Dl49Tests(unittest.TestCase):
    def test_dl49_five_steps_only_during_stage_b(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            updater.write_fence(root, updater.new_fence(spec))
            idle = updater.rollback_stage_b(spec, root, docker, pg)
            self.assertFalse(idle["ran"])
            self.assertEqual(idle["steps"], [])
            self.assertEqual(pg.production_restores, 0)
            arm(spec, docker, pg, root, helpers=["mega2-stage-b-website-tx001"])
            result = updater.rollback_stage_b(spec, root, docker, pg)
            self.assertEqual(
                result["steps"],
                ["block_connections", "remove_helpers", "restore_images", "restore_acl", "clear_phase"],
            )
            self.assertTrue(any("REVOKE CONNECT" in sql and "mega_app" in sql for sql, _params in pg.queries))
            self.assertEqual(updater.load_fence(root)["subphase"], "cleared")
            self.assertEqual(result["data"], {"verified": ["mega", "megaui"], "restored": ["mega", "megaui"]})
            self.assertEqual(pg.outbox, [("outbox-row",)])
            self.assertEqual(pg.schemas["mega"], ["items"])
            self.assertEqual(pg.table_rows, {"mega": {"items": [[1, "old"]]}, "megaui": {"pages": [[1, "old"]]}})

    def _refused(self, damage, message):
        """The rollback must stop with the write lock and the fence in place."""
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            arm(spec, docker, pg, root)
            damage(Path(root), pg)
            with self.assertRaises(updater.UpdateError) as caught:
                updater.rollback_stage_b(spec, root, docker, pg)
            self.assertIn(message, caught.exception.message)
            self.assertEqual(updater.load_fence(root)["subphase"], "stage_b_mutating")
            self.assertEqual(pg.grants, [])
            self.assertFalse(pg.can_connect("mega_app", "mega"))
        return pg

    def test_dl49_damaged_or_missing_backup_blocks_before_any_restore(self):
        first = "stage-b-backup-tx001-0.sql"
        second = "stage-b-backup-tx001-1.sql"
        pg = self._refused(lambda root, _pg: (root / second).unlink(), "backup is missing for megaui")
        self.assertEqual(pg.restored, [])
        pg = self._refused(lambda root, _pg: (root / second).write_text("{}\n", encoding="utf-8"), "damaged for megaui")
        self.assertEqual(pg.restored, [])

        def link(root, _pg):
            (root / first).rename(root / "elsewhere")
            (root / first).symlink_to(root / "elsewhere")

        self.assertEqual(self._refused(link, "backup is missing for mega").restored, [])

        def other_generation(root, _pg):
            fence = updater.load_fence(root)
            fence["stage_b_backup"]["generation"] = 2
            updater.write_fence(root, fence)

        self.assertEqual(self._refused(other_generation, "another generation").restored, [])

    def test_dl49_restore_is_verified_against_a_new_dump(self):
        pg = self._refused(lambda _root, pg: setattr(pg, "restore_ignored", True), "does not match its backup")
        self.assertEqual(pg.restored, ["mega"])
        self._refused(lambda _root, pg: setattr(pg, "restore_fail", True), "backup restore failed for mega")

    def test_dl49_unchanged_database_is_verified_but_not_rewritten(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            arm(spec, docker, pg, root)
            pg.table_rows["megaui"] = {"pages": [[1, "old"]]}
            result = updater.rollback_stage_b(spec, root, docker, pg)
            self.assertEqual(result["data"], {"verified": ["mega", "megaui"], "restored": ["mega"]})
            self.assertEqual(pg.restored, ["mega"])

    def test_dl49_dump_digest_ignores_only_the_restrict_token(self):
        with tempfile.TemporaryDirectory() as raw:
            one, two, three = (Path(raw) / name for name in "abc")
            one.write_bytes(b"\\restrict AAA\nCREATE TABLE t ();\n\\unrestrict AAA\n")
            two.write_bytes(b"\\restrict BBB\nCREATE TABLE t ();\n\\unrestrict BBB\n")
            three.write_bytes(b"\\restrict AAA\nCREATE TABLE u ();\n\\unrestrict AAA\n")
            self.assertEqual(updater._dump_digest(one), updater._dump_digest(two))
            self.assertNotEqual(updater._dump_digest(one), updater._dump_digest(three))

    def test_dl49_generation_unchanged(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            path = write_manifest(root)
            before = path.read_bytes()
            arm(spec, docker, pg, root)
            result = updater.rollback_stage_b(spec, root, docker, pg)
            self.assertEqual(result["generation"], spec["generation"])
            self.assertEqual(result["generation"], 3)
            self.assertEqual(path.read_bytes(), before)
            stale = dict(spec)
            stale["generation"] = 4
            stale["tx_id"] = "tx002"
            fence = updater.load_fence(root)
            fence["subphase"] = "stage_b_mutating"
            updater.write_fence(root, fence)
            with self.assertRaises(updater.UpdateError) as caught:
                updater.rollback_stage_b(stale, root, docker, pg)
            self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
            self.assertEqual(updater.load_fence(root)["subphase"], "stage_b_mutating")

    def test_dl49_restored_image_is_old_image_id(self):
        spec, docker, pg = updater.open_world()
        spec["services"].append(updater.make_container("megaui", image_id=OTHER_OLD))
        docker.seed(spec)
        docker.images.add(OTHER_OLD)
        with tempfile.TemporaryDirectory() as root:
            arm(spec, docker, pg, root)
            docker.containers.pop("mega2", None)
            result = updater.rollback_stage_b(spec, root, docker, pg)
            self.assertEqual(result["images"]["mega2"], spec["old_image_id"])
            self.assertEqual(result["images"]["megaui"], OTHER_OLD)
            self.assertEqual(docker.containers["mega2"]["image_id"], spec["old_image_id"])
            self.assertEqual(docker.containers["megaui"]["image_id"], OTHER_OLD)
            self.assertTrue(any(call and call[0] == "compose" and "--pull" in call and "never" in call for call in docker.calls))
            self.assertTrue((Path(root) / "rollback-compose-tx001.yml").is_file())
            compose = (Path(root) / "rollback-compose-tx001.yml").read_text(encoding="utf-8")
            self.assertIn("image: mega2-rollback/mega2/mega2:tx001", compose)
            self.assertIn("image: mega2-rollback/mega2/megaui:tx001", compose)
            self.assertNotEqual(docker.tags.get("mega2-rollback/mega2/megaui:tx001"), spec["old_image_id"])

    def test_dl49_missing_image_does_not_pull(self):
        spec, docker, pg = updater.open_world()
        docker.images.discard(spec["old_image_id"])
        with tempfile.TemporaryDirectory() as root:
            arm(spec, docker, pg, root)
            with self.assertRaises(updater.UpdateError) as caught:
                updater.rollback_stage_b(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "ROLLBACK_IMAGE_MISSING")
            digest = spec["services"][0]["repo_digest"].split(":", 1)[1]
            self.assertIn("%s@sha256:%s" % (spec["repo"], digest), caught.exception.message)
            self.assertNotIn(spec["old_image_id"].split(":", 1)[1], caught.exception.message)
            self.assertNotIn(spec["candidate_digest"], caught.exception.message)
            self.assertFalse(any(argv and argv[0] == "pull" for argv in docker.calls))
            self.assertEqual(updater.load_fence(root)["subphase"], "stage_b_mutating")

    def test_dl49_helpers_removed(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            arm(spec, docker, pg, root, helpers=["mega2-stage-b-pg-tx001", "mega2-stage-b-website-tx001"])
            updater.rollback_stage_b(spec, root, docker, pg)
            self.assertNotIn("mega2-stage-b-pg-tx001", docker.containers)
            self.assertNotIn("mega2-stage-b-website-tx001", docker.containers)
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            arm(spec, docker, pg, root, helpers=["mega2-stage-b-website-tx001"])
            original = docker.run

            def fail_cleanup(argv=None, *extra):
                parts = list(argv or []) + list(extra)
                if parts and parts[0] in {"stop", "rm"}:
                    docker.calls.append([str(part) for part in parts])
                    return 1, "", "engine unavailable"
                return original(argv, *extra)

            docker.run = fail_cleanup
            with self.assertRaises(updater.UpdateError):
                updater.rollback_stage_b(spec, root, docker, pg)
            self.assertIn("mega2-stage-b-website-tx001", docker.containers)
            self.assertEqual(updater.load_fence(root)["subphase"], "stage_b_mutating")
            self.assertEqual(pg.outbox, [("mutated",)])

    def test_dl49_database_b_stays_writable(self):
        spec, docker, pg = updater.open_world()
        saved = pg.saved_acl["B"]
        with tempfile.TemporaryDirectory() as root:
            arm(spec, docker, pg, root)
            probes_before = len(pg.b_probes)
            updater.rollback_stage_b(spec, root, docker, pg)
            self.assertNotIn("B", pg.revokes)
            self.assertEqual(updater._read_datacl(pg, "B"), saved)
            self.assertTrue(pg.can_connect("app", "B"))
            self.assertEqual(set(pg.b_probes), {"B"})
            # Once behind the lock and once after access returned.
            self.assertEqual(len(pg.b_probes) - probes_before, 2)

    def test_dl49_crash_after_the_first_grant_keeps_new_rows(self):
        def after_grant(pg):
            original = pg.execute

            def execute(sql, params=None):
                result = original(sql, params)
                if sql.startswith("GRANT CONNECT"):
                    raise KeyboardInterrupt("the process is lost")
                return result

            pg.execute = execute
            return lambda: setattr(pg, "execute", original)

        def failed_probe(pg):
            original = pg.probe_database_writable
            pg.probe_database_writable = lambda db: (_ for _ in ()).throw(RuntimeError("probe lost")) \
                if pg.grants else original(db)
            return lambda: setattr(pg, "probe_database_writable", original)

        for fault in (after_grant, failed_probe):
            with self.subTest(fault=fault.__name__), tempfile.TemporaryDirectory() as root:
                spec, docker, pg = updater.open_world()
                write_manifest(root)
                arm(spec, docker, pg, root)
                repair = fault(pg)
                with self.assertRaises((KeyboardInterrupt, RuntimeError, updater.UpdateError)):
                    updater.rollback_stage_b(spec, root, docker, pg)
                repair()
                self.assertEqual(updater.load_fence(root)["subphase"], "restore_complete")
                self.assertEqual(sorted(pg.restored), ["mega", "megaui"])
                # A client that has CONNECT again commits a row before the re-entry.
                pg.table_rows["mega"]["items"].append([99, "written after the first grant"])
                rows = copy.deepcopy(pg.table_rows)
                pg.role_connlimits["mega_app"] = -1
                phase = updater.recover_interrupted_update(
                    updater.base_spec(services=spec["services"]), root, docker, pg, updater.load_fence(root))
                self.assertEqual(phase, "restore_complete")
                self.assertEqual(pg.table_rows, rows)
                self.assertEqual(sorted(pg.restored), ["mega", "megaui"])
                self.assertFalse(updater.fence_path(root).exists())
                self.assertTrue(all(pg.connect_privilege("mega_app", db) for db in spec["managed_dbs"]))

    def test_dl49_restore_complete_is_durable_before_the_first_grant(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            arm(spec, docker, pg, root)
            original = pg.execute
            phases = []

            def execute(sql, params=None):
                if sql.startswith("GRANT CONNECT"):
                    phases.append(updater.load_fence(root)["subphase"])
                return original(sql, params)

            pg.execute = execute
            updater.rollback_stage_b(spec, root, docker, pg)
            self.assertTrue(phases)
            self.assertEqual(set(phases), {"restore_complete"})
            self.assertEqual(updater.load_fence(root)["subphase"], "cleared")

    def test_dl49_acl_restored_in_reverse_apply_order(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            arm(spec, docker, pg, root)
            updater.rollback_stage_b(spec, root, docker, pg)
            grant_sql = [sql for sql, _params in pg.queries if sql.startswith("GRANT CONNECT")]
            grant_dbs = []
            for sql in grant_sql:
                db = sql.split("DATABASE ", 1)[1].split(" ", 1)[0].strip('"')
                if not grant_dbs or grant_dbs[-1] != db:
                    grant_dbs.append(db)
            self.assertEqual(grant_dbs, list(reversed(spec["apply_order"])))
            self.assertTrue(grant_sql)
            for db in spec["managed_dbs"]:
                saved_roles = set()
                raw = str(pg.saved_acl[db])
                body = raw[1:-1] if raw.startswith("{") and raw.endswith("}") else raw
                for item in [part.strip() for part in body.split(",") if part.strip()]:
                    saved_roles.add(item.split("=", 1)[0])
                self.assertEqual(pg._acl_roles(db), saved_roles)
                self.assertTrue(pg.connect_privilege("mega_app", db))
                self.assertNotIn("PUBLIC", pg._acl_roles(db))
            live = {entry["role"]: sorted(entry["config"]) for entry in pg.role_settings["mega"]}
            self.assertEqual(live, {0: ["search_path=\"$user\", public", "statement_timeout=5s"], 12: ["work_mem=8MB"]})
            self.assertEqual(pg.role_connlimits["mega_app"], -1)
            incomplete = updater.load_fence(root)
            incomplete["subphase"] = "stage_b_mutating"
            incomplete["orig_managed_db_acl"] = {"megaui": pg.saved_acl["megaui"]}
            updater.write_fence(root, incomplete)
            grants_before = list(pg.grants)
            with self.assertRaises(updater.UpdateError):
                updater.rollback_stage_b(spec, root, docker, pg)
            self.assertEqual(pg.grants, grants_before)

    def test_dl49_backup_restore_only_in_stage_b(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            fence = updater.new_fence(spec)
            fence["subphase"] = "fencing_services_and_db"
            fence["orig_managed_db_acl"] = {db: pg.saved_acl[db] for db in spec["managed_dbs"]}
            updater.write_fence(root, fence)
            pg.outbox = [("mutated",)]
            idle = updater.rollback_stage_b(spec, root, docker, pg)
            self.assertFalse(idle["ran"])
            self.assertEqual(pg.production_restores, 0)
            self.assertEqual(pg.outbox, [("mutated",)])
            arm(spec, docker, pg, root)
            for path in Path(root).glob("stage-b-backup-*"):
                path.unlink()
            with self.assertRaises(updater.UpdateError):
                updater.rollback_stage_b(spec, root, docker, pg)
            self.assertEqual(updater.load_fence(root)["subphase"], "stage_b_mutating")
            self.assertEqual(pg.production_restores, 0)

    def test_dl49_cli_stays_closed(self):
        self.assertTrue(updater.UPDATE_CLI_OPEN)
        sh = Path(__file__).resolve().parents[2] / "scripts" / "deploy_local" / "sh_40_ops.sh"
        plain = _isolated_update(["bash", str(sh), "update"])
        self.assertNotEqual(plain.returncode, 0)
        self.assertNotIn("UPDATE_NOT_YET_ENABLED", plain.stdout + plain.stderr)
        self.assertIn("UPDATE_PRECHECK_FAILED", plain.stdout + plain.stderr)
        self.assertTrue(updater.UPDATE_CHECK_OPEN)


class ShellEntryPointTests(unittest.TestCase):
    """`sh_40_ops.sh` keeps `update` wired into the updater module."""

    def test_dl49_update_entry_point_dispatches(self):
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
