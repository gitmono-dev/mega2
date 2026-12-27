"""Wave 5D Part 2: DL-111 / DL-148 revoke unfreeze storage restore and rebuild."""
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_SCRIPTS))
from deploy_local.py import backup_restore as br
from deploy_local.py import migrator as mg


class ManagedPg:
    """Managed-database session: drain, ACL writes, and datacl readback."""

    def __init__(self, databases, *, terminate=True, fail_statement=None, remaining=()):
        self.databases = {name: list(acl) if acl is not None else None for name, acl in databases.items()}
        self.terminate = terminate
        self.fail_statement = fail_statement
        self.remaining = list(remaining)
        self.autocommit = True
        self.queries = []
        self.executed = []
        self.events = []

    def query(self, sql, params=()):
        self.queries.append((sql, tuple(params)))
        self.events.append(("query", sql))
        if "pg_terminate_backend" in sql:
            return [{"pg_terminate_backend": self.terminate}]
        if "FROM pg_stat_activity" in sql:
            return list(self.remaining)
        if "SELECT datname, datacl FROM pg_database" in sql:
            name = params[0]
            if name not in self.databases:
                return []
            return [{"datname": name, "datacl": self.databases[name]}]
        if sql.startswith("SELECT 1 AS live"):
            return [{"live": 1}]
        return []

    def execute(self, sql, params=()):
        self.executed.append((sql, tuple(params)))
        self.events.append(("execute", sql))
        if self.fail_statement and self.fail_statement in sql:
            raise RuntimeError("acl statement failed")
        self._apply(sql)
        return 1

    def _apply(self, sql):
        parts = sql.split()
        if len(parts) < 7 or parts[3] != "DATABASE":
            return
        db = parts[4]
        grantee = parts[6]
        acl = list(self.databases.get(db) or [])
        token = "=c/postgres" if grantee == "PUBLIC" else "%s=c/postgres" % grantee
        if parts[0] == "GRANT":
            if token not in acl:
                acl.append(token)
        elif parts[0] == "REVOKE":
            acl = [item for item in acl if item != token and not item.startswith(token.split("=")[0] + "=")]
        self.databases[db] = acl


class UnrelatedPg:
    """Session connected to unrelated database B. A second plain CREATE fails."""

    def __init__(self, database="unrelated"):
        self.database = database
        self.created = False
        self.temp_rows = []
        self.queries = []
        self.executed = []

    def query(self, sql, params=()):
        self.queries.append((sql, tuple(params)))
        if "current_database()" in sql:
            return [{"db": self.database}]
        if "pg_database WHERE datname = %s" in sql:
            return [{"datname": params[0]}] if params and params[0] == self.database else []
        if sql.startswith("SELECT 1 AS live"):
            return [{"live": 1}]
        if "SELECT token FROM mega2_freeze_live" in sql:
            return [{"token": token} for token in self.temp_rows]
        return []

    def execute(self, sql, params=()):
        self.executed.append((sql, tuple(params)))
        if "CREATE TEMP TABLE" in sql and "mega2_freeze_live" in sql:
            if self.created and "IF NOT EXISTS" not in sql:
                raise RuntimeError('relation "mega2_freeze_live" already exists')
            self.created = True
            return 1
        if "INSERT INTO mega2_freeze_live" in sql:
            self.temp_rows.append(params[0])
            return 1
        return 1


def lock_state(**overrides):
    state = {
        "apply_order": ["mega2", "views"],
        "maintenance_db": "postgres",
        "roles": ["mega2_app"],
        "databases": {
            "mega2": {
                "public_connect": False,
                "role_connect": {"mega2_app": True},
                "orig_managed_db_acl": ["mega2_app=c/postgres"],
            },
            "views": {
                "public_connect": True,
                "role_connect": {"mega2_app": True},
                "orig_managed_db_acl": ["=c/postgres"],
            },
        },
    }
    state.update(overrides)
    return state


def write_group(root, name, marker_names):
    frozen = Path(root) / ("frozen-" + name)
    frozen.mkdir()
    payload = frozen / "data.txt"
    payload.write_text(name, encoding="utf-8")
    for marker in marker_names:
        (frozen / marker).write_text("owner", encoding="utf-8")
    src = Path(root) / ("live-" + name)
    return frozen, src


class D111RevokeStorageTests(unittest.TestCase):
    def test_dl111_remount_groups_rw_reports_zero_st_rdonly(self):
        flags = {"/mnt/one": int(getattr(os, "ST_RDONLY", 1)), "/mnt/two": int(getattr(os, "ST_RDONLY", 1))}
        calls = []

        def statvfs(path):
            return type("StatVfs", (), {"f_flag": flags[str(path)]})()

        class Host:
            def run(self, argv):
                calls.append([str(part) for part in argv])
                flags[str(argv[-1])] = 0
                return 0, "", ""

        document = {"mount_groups": {"/mnt/one": {}, "/mnt/two": {}}}
        result = mg.remount_groups_after_revoke(document, host=Host(), statvfs=statvfs)
        self.assertEqual(result["count"], 2)
        self.assertEqual([item["st_rdonly"] for item in result["mounts"]], [0, 0])
        self.assertEqual(result["st_rdonly_total"], 0)
        self.assertEqual([call[-1] for call in calls], ["/mnt/one", "/mnt/two"])
        self.assertTrue(all(call[:3] == ["mount", "-o", "remount,rw"] for call in calls))

        class FailingHost:
            def run(self, argv):
                return 1, "", "remount refused"

        with self.assertRaises(mg.MigrateError) as failed:
            mg.remount_groups_after_revoke(document, host=FailingHost(), statvfs=statvfs)
        self.assertEqual(failed.exception.code, "STORAGE_FENCE_UNPROVABLE")

        flags["/mnt/two"] = int(getattr(os, "ST_RDONLY", 1))

        class PartialHost:
            def run(self, argv):
                if str(argv[-1]) == "/mnt/one":
                    flags["/mnt/one"] = 0
                return 0, "", ""

        with self.assertRaises(mg.MigrateError) as stubborn:
            mg.remount_groups_after_revoke(document, host=PartialHost(), statvfs=statvfs)
        self.assertEqual(stubborn.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertEqual(mg.measure_st_rdonly("/mnt/two", statvfs=statvfs), 1)

    def test_dl111_posix_bits_and_reverse_rename_keep_owner_markers(self):
        with tempfile.TemporaryDirectory() as tmp:
            first, first_src = write_group(tmp, "one", [".mega2-owner-mega2"])
            second, second_src = write_group(tmp, "two", [".mega2-owner-mega2", ".mega2-owner-views"])
            renamed = [
                {"src": str(first_src), "frozen": str(first), "owner_markers": [".mega2-owner-mega2"]},
                {"src": str(second_src), "frozen": str(second),
                 "owner_markers": [".mega2-owner-mega2", ".mega2-owner-views"]},
            ]
            before = stat.S_IMODE(os.stat(first / "data.txt").st_mode)
            seal = mg.seal_frozen_groups(renamed)
            document = {"renamed": renamed}
            mg.bind_sealed_modes(document, seal)
            self.assertEqual(stat.S_IMODE(os.stat(first / "data.txt").st_mode) & 0o222, 0)
            result = mg.restore_posix_and_renames_after_revoke(document)
            self.assertEqual(
                result["events"],
                [("posix", str(first)), ("posix", str(second)),
                 ("rename", str(second_src)), ("rename", str(first_src))],
            )
            self.assertTrue(result["reverse"])
            self.assertTrue(first_src.is_dir())
            self.assertTrue(second_src.is_dir())
            self.assertFalse(first.exists())
            self.assertEqual(stat.S_IMODE(os.stat(first_src / "data.txt").st_mode), before)
            self.assertEqual(
                result["owner_markers"][str(second_src)],
                [".mega2-owner-mega2", ".mega2-owner-views"],
            )
            self.assertEqual(result["owner_marker_count"], 3)

    def test_dl111_missing_modes_markers_and_collisions_refuse_before_rename(self):
        with tempfile.TemporaryDirectory() as tmp:
            frozen, src = write_group(tmp, "one", [".mega2-owner-mega2", ".mega2-owner-views"])
            other, other_src = write_group(tmp, "two", [".mega2-owner-mega2"])
            renamed = [
                {"src": str(src), "frozen": str(frozen),
                 "owner_markers": [".mega2-owner-mega2", ".mega2-owner-views"]},
                {"src": str(other_src), "frozen": str(other), "owner_markers": [".mega2-owner-mega2"]},
            ]
            (frozen / ".mega2-owner-views").unlink()
            seal = mg.seal_frozen_groups(renamed)
            document = {"renamed": renamed}
            mg.bind_sealed_modes(document, seal)
            bare = {"renamed": renamed}
            with self.assertRaises(mg.MigrateError) as missing_modes:
                mg.restore_posix_and_renames_after_revoke(bare)
            self.assertEqual(missing_modes.exception.code, "FREEZE_STATE_MODES")
            self.assertTrue(frozen.exists())
            self.assertFalse(src.exists())
            self.assertEqual(stat.S_IMODE(os.stat(frozen / "data.txt").st_mode) & 0o222, 0)

            with self.assertRaises(mg.MigrateError) as missing_marker:
                mg.restore_posix_and_renames_after_revoke(document)
            self.assertEqual(missing_marker.exception.code, "UNFREEZE_OWNER_MARKER_MISSING")
            self.assertTrue(frozen.exists())
            self.assertTrue(other.exists())
            self.assertFalse(src.exists())
            self.assertFalse(other_src.exists())

        with tempfile.TemporaryDirectory() as tmp:
            frozen, src = write_group(tmp, "one", [".mega2-owner-mega2"])
            other, other_src = write_group(tmp, "two", [".mega2-owner-mega2"])
            renamed = [
                {"src": str(src), "frozen": str(frozen), "owner_markers": [".mega2-owner-mega2"]},
                {"src": str(other_src), "frozen": str(other), "owner_markers": [".mega2-owner-mega2"]},
            ]
            document = {"renamed": renamed}
            mg.bind_sealed_modes(document, mg.seal_frozen_groups(renamed))
            other_src.mkdir()
            with self.assertRaises(mg.MigrateError) as collision:
                mg.restore_posix_and_renames_after_revoke(document)
            self.assertEqual(collision.exception.code, "UNFREEZE_RENAME_COLLISION")
            self.assertTrue(frozen.exists())
            self.assertTrue(other.exists())
            self.assertFalse(src.exists())

    def test_dl111_scoped_pg_terminate_then_reverse_apply_order_keeps_db_b_writable(self):
        initial = {
            "mega2": ["mega2_app=c/postgres"],
            "views": ["=c/postgres"],
        }
        pg = ManagedPg(initial)
        unrelated = UnrelatedPg()
        document = {"external_pg_lock_state": lock_state()}
        result = mg.return_external_pg_after_revoke(
            pg, document, maintenance_db="postgres",
            unrelated_db="unrelated", unrelated_pg=unrelated,
        )
        drain = [item for item in pg.queries if "pg_terminate_backend" in item[0]]
        self.assertEqual(len(drain), 1)
        self.assertIn("datname = ANY(%s)", drain[0][0])
        self.assertIn("usename = ANY(%s)", drain[0][0])
        self.assertEqual(drain[0][1][0], ["mega2", "views"])
        self.assertEqual(drain[0][1][1], ["mega2_app"])
        statements = [sql for sql, _params in pg.executed]
        self.assertEqual(statements, [
            "GRANT CONNECT ON DATABASE views TO PUBLIC",
            "REVOKE CONNECT ON DATABASE views FROM mega2_app",
            "REVOKE CONNECT ON DATABASE mega2 FROM PUBLIC",
            "GRANT CONNECT ON DATABASE mega2 TO mega2_app",
        ])
        self.assertEqual(pg.databases["views"], ["=c/postgres"])
        self.assertEqual(pg.databases["mega2"], ["mega2_app=c/postgres"])
        self.assertGreaterEqual(len(result["unrelated_samples"]), 4)
        self.assertTrue(all(sample["write"] for sample in result["unrelated_samples"]))
        self.assertTrue(any("INSERT INTO mega2_freeze_live" in sql for sql, _params in unrelated.executed))
        self.assertTrue(any("IF NOT EXISTS" in sql for sql, _params in unrelated.executed))
        self.assertFalse(any("mega2_freeze_live" in sql for sql, _params in pg.executed))
        event_kinds = [kind for kind, _sql in pg.events]
        self.assertLess(event_kinds.index("query"), event_kinds.index("execute"))

        blocked = ManagedPg(initial, terminate=False)
        with self.assertRaises(mg.MigrateError) as drained:
            mg.return_external_pg_after_revoke(
                blocked, document, unrelated_db="unrelated", unrelated_pg=UnrelatedPg(),
            )
        self.assertEqual(drained.exception.code, "EXTERNAL_PG_DRAIN_INCOMPLETE")
        self.assertEqual(blocked.executed, [])

        partial = lock_state(apply_order=["views"])
        skipped = ManagedPg(initial)
        with self.assertRaises(mg.MigrateError) as coverage:
            mg.return_external_pg_after_revoke(
                skipped, {"external_pg_lock_state": partial},
                unrelated_db="unrelated", unrelated_pg=UnrelatedPg(),
            )
        self.assertEqual(coverage.exception.code, "EXTERNAL_PG_LOCK_STATE")
        self.assertEqual(skipped.queries, [])

        failing = ManagedPg(initial, fail_statement="DATABASE views FROM mega2_app")
        with self.assertRaises(mg.MigrateError) as continued:
            mg.return_external_pg_after_revoke(
                failing, document, unrelated_db="unrelated", unrelated_pg=UnrelatedPg(),
            )
        self.assertEqual(continued.exception.code, "EXTERNAL_PG_RESTORE_INCOMPLETE")
        self.assertTrue(any("DATABASE mega2 TO mega2_app" in sql for sql, _params in failing.executed))

        wrong = UnrelatedPg(database="postgres")
        with self.assertRaises(mg.MigrateError) as target:
            mg.return_external_pg_after_revoke(
                ManagedPg(initial), document, unrelated_db="unrelated", unrelated_pg=wrong,
            )
        self.assertEqual(target.exception.code, "EXTERNAL_PG_UNRELATED_DB_MISSING")

    def test_dl111_revoke_receipt_cli_stays_closed(self):
        opened = bool(getattr(mg, "MIGRATE_REVOKE_RECEIPT_CLI_OPEN", False))
        out = io.StringIO()
        err = io.StringIO()
        code = mg.migrate_cli(["unfreeze", "--revoke-receipt", "/nonexistent"], out=out, err=err)
        self.assertEqual(code, 2)
        if opened:
            self.assertIs(mg.MIGRATE_REVOKE_RECEIPT_CLI_OPEN, True)
            self.assertIn("REVOKE_RECEIPT_REQUIRED", err.getvalue())
            self.assertNotIn("MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED", err.getvalue())
            return
        self.assertIs(mg.MIGRATE_REVOKE_RECEIPT_CLI_OPEN, False)
        self.assertIn("MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED", err.getvalue())
        self.assertNotIn("REVOKE_RECEIPT_REQUIRED", err.getvalue())


def rollback_services_fixture(tx_id):
    services = {}
    for name, image_id, running, policy in (
        ("mega2", "sha256:mega2-rollback", True, "unless-stopped"),
        ("megaui", "sha256:megaui-rollback", False, "no"),
    ):
        services[name] = {
            "existed": True,
            "image_ref": "mega2-" + name,
            "image_id": image_id,
            "repo_digests": ["registry/%s@sha256:aaa" % name],
            "rollback_tag": mg.freeze_rollback_tag(tx_id, name),
            "was_running": running,
            "restart_policy": policy,
            "max_retry_count": 0,
        }
    return services


class RollbackDocker:
    """Compose creates project-scoped ids; a bare service name is a different stale container."""

    def __init__(self, services, *, project="mega2", missing_images=(), image_overrides=None):
        self.services = services
        self.project = project
        self.missing_images = set(missing_images)
        self.image_overrides = dict(image_overrides or {})
        self.calls = []
        self.tags = {}
        self.started = []
        self.containers = {}
        for name, snapshot in services.items():
            stale = "stale-" + name
            self.containers[stale] = {
                "Id": stale, "Image": "sha256:stale-image",
                "HostConfig": {"RestartPolicy": {"Name": "no"}},
                "State": {"Running": False},
            }
            self.containers[name] = self.containers[stale]

    def run(self, argv):
        argv = [str(part) for part in argv]
        self.calls.append(argv)
        if argv[:2] == ["image", "inspect"]:
            image = argv[2]
            if image in self.missing_images:
                return 1, "", "Error: No such image: %s" % image
            return 0, json.dumps([{"Id": image}]), ""
        if argv and argv[0] == "tag":
            self.tags[argv[2]] = argv[1]
            return 0, "", ""
        if argv and argv[0] == "compose" and "up" in argv:
            name = argv[-1]
            path = Path(argv[argv.index("-f") + 1])
            pinned = br.parse_rollback_compose(path.read_text(encoding="utf-8"))
            tag = pinned.get(name)
            image = self.image_overrides.get(name)
            if image is None:
                image = self.services[name]["image_id"] if tag == self.services[name]["rollback_tag"] else tag
            cid = "%s-%s-1" % (self.project, name)
            self.containers[cid] = {
                "Id": cid,
                "Image": image,
                "HostConfig": {"RestartPolicy": {"Name": "no"}},
                "State": {"Running": False},
            }
            self.containers[name + "-compose"] = cid
            return 0, "", ""
        if argv and argv[0] == "compose" and "ps" in argv:
            name = argv[-1]
            cid = self.containers.get(name + "-compose")
            return (0, cid + "\n", "") if cid else (0, "", "")
        if argv and argv[0] == "inspect":
            target = argv[1]
            if target in self.containers and isinstance(self.containers[target], dict) and "Image" in self.containers[target]:
                return 0, json.dumps([self.containers[target]]), ""
            return 1, "", "no such container"
        if argv and argv[0] == "update":
            target = argv[-1]
            policy = argv[1].split("=", 1)[1]
            self.containers[target]["HostConfig"]["RestartPolicy"]["Name"] = policy
            return 0, "", ""
        if argv and argv[0] == "start":
            target = argv[1]
            self.started.append(target)
            self.containers[target]["State"]["Running"] = True
            return 0, "", ""
        return 0, "", ""


class D148RevokeRebuildTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.authority = self.root / "authority"
        self.authority.mkdir(mode=0o700)
        self.tx_id = "tx-148"
        self.services = rollback_services_fixture(self.tx_id)
        self.compose_path = mg.write_freeze_rollback_compose(self.authority, self.services, self.tx_id)

    def tearDown(self):
        self.tmp.cleanup()

    def test_dl148_rebuild_verifies_image_starts_only_was_running_and_refreshes_pins(self):
        docker = RollbackDocker(self.services)
        document = {"services": self.services, "rollback_tags": {}}
        result = mg.rebuild_services_after_revoke(
            docker, self.authority, document, self.tx_id, project="mega2",
        )
        self.assertEqual(sorted(result["rebuilt"]), ["mega2", "megaui"])
        self.assertEqual(result["started"], ["mega2"])
        self.assertEqual(result["left_stopped"], ["megaui"])
        self.assertEqual(docker.started, ["mega2-mega2-1"])
        self.assertEqual(docker.containers["mega2-mega2-1"]["Image"], "sha256:mega2-rollback")
        self.assertEqual(docker.containers["mega2-megaui-1"]["Image"], "sha256:megaui-rollback")
        self.assertFalse(docker.containers["stale-mega2"]["State"]["Running"])
        self.assertEqual(
            docker.containers["mega2-mega2-1"]["HostConfig"]["RestartPolicy"]["Name"], "unless-stopped",
        )
        self.assertEqual(docker.containers["mega2-megaui-1"]["HostConfig"]["RestartPolicy"]["Name"], "no")
        self.assertEqual(docker.tags["mega2-active/mega2/mega2:current"], "sha256:mega2-rollback")
        self.assertEqual(docker.tags["mega2-active/mega2/megaui:current"], "sha256:megaui-rollback")
        self.assertEqual(result["verified"]["mega2"]["container_id"], "mega2-mega2-1")
        override = Path(result["override"]["path"])
        self.assertEqual(stat.S_IMODE(os.stat(override).st_mode), 0o600)
        text = override.read_text(encoding="utf-8")
        self.assertIn("sha256:mega2-rollback", text)
        self.assertIn("pull_policy: never", text)
        self.assertNotIn(":latest", text)
        self.assertGreater(result["latest"]["calls"], 0)

    def test_dl148_missing_image_and_service_set_refuse_before_rebuild(self):
        docker = RollbackDocker(self.services, missing_images={"sha256:megaui-rollback"})
        document = {"services": self.services}
        with self.assertRaises(mg.MigrateError) as missing:
            mg.rebuild_services_after_revoke(docker, self.authority, document, self.tx_id)
        self.assertEqual(missing.exception.code, "ROLLBACK_IMAGE_MISSING")
        self.assertFalse(any(call and call[0] == "compose" for call in docker.calls))
        self.assertEqual(docker.started, [])

        self.compose_path.write_text(
            "services:\n  megaui:\n    image: %s\n    pull_policy: never\n"
            % self.services["megaui"]["rollback_tag"],
            encoding="utf-8",
        )
        omitted = RollbackDocker(self.services)
        with self.assertRaises(mg.MigrateError) as partial:
            mg.rebuild_services_after_revoke(omitted, self.authority, document, self.tx_id)
        self.assertEqual(partial.exception.code, "ROLLBACK_SERVICE_SET")
        self.assertEqual(omitted.calls, [])

        self.compose_path.write_text("services:\n", encoding="utf-8")
        empty = RollbackDocker(self.services)
        with self.assertRaises(mg.MigrateError) as blank:
            mg.rebuild_services_after_revoke(empty, self.authority, document, self.tx_id)
        self.assertEqual(blank.exception.code, "ROLLBACK_SERVICE_SET")
        self.assertEqual(empty.started, [])

    def test_dl148_image_drift_unqualified_tag_and_non_boolean_restart_are_refused(self):
        document = {"services": self.services}
        drifted = RollbackDocker(self.services, image_overrides={"mega2": "sha256:other"})
        with self.assertRaises(mg.MigrateError) as drift:
            mg.rebuild_services_after_revoke(drifted, self.authority, document, self.tx_id)
        self.assertEqual(drift.exception.code, "ROLLBACK_IMAGE_DRIFT")
        self.assertEqual(drifted.started, [])

        self.compose_path.write_text(
            "services:\n  mega2:\n    image: registry/team/mega2\n  megaui:\n    image: %s\n"
            % self.services["megaui"]["rollback_tag"],
            encoding="utf-8",
        )
        unqualified = RollbackDocker(self.services)
        with self.assertRaises(mg.MigrateError) as floating:
            mg.rebuild_services_after_revoke(unqualified, self.authority, document, self.tx_id)
        self.assertEqual(floating.exception.code, "SHARED_LATEST_MUTATION")
        self.assertFalse(any(call[:1] == ["tag"] for call in unqualified.calls))

        class LatestClient:
            def run(self, argv):
                return 0, "", ""

        with self.assertRaises(mg.MigrateError) as latest:
            mg.guarded_revoke_docker_run(LatestClient(), ["tag", "sha256:x", "mega2:latest"])
        self.assertEqual(latest.exception.code, "SHARED_LATEST_MUTATION")
        with self.assertRaises(mg.MigrateError) as bare:
            mg.guarded_revoke_docker_run(LatestClient(), ["tag", "sha256:x", "registry/team/mega2"])
        self.assertEqual(bare.exception.code, "SHARED_LATEST_MUTATION")

        mg.write_freeze_rollback_compose(self.authority, self.services, self.tx_id)
        bad = rollback_services_fixture(self.tx_id)
        bad["megaui"]["was_running"] = "false"
        flagged = RollbackDocker(bad)
        with self.assertRaises(mg.MigrateError) as flag:
            mg.rebuild_services_after_revoke(flagged, self.authority, {"services": bad}, self.tx_id)
        self.assertEqual(flag.exception.code, "ROLLBACK_SERVICE_SET")
        self.assertEqual(flagged.calls, [])

    def test_dl148_missing_rollback_compose_is_refused(self):
        docker = RollbackDocker(self.services)
        with self.assertRaises(mg.MigrateError) as caught:
            mg.rebuild_services_after_revoke(docker, self.authority, {"services": self.services}, "missing-tx")
        self.assertEqual(caught.exception.code, "ROLLBACK_COMPOSE_MISSING")
        self.assertEqual(docker.calls, [])

    def test_dl148_revoke_receipt_cli_stays_closed(self):
        opened = bool(getattr(mg, "MIGRATE_REVOKE_RECEIPT_CLI_OPEN", False))
        out = io.StringIO()
        err = io.StringIO()
        code = mg.migrate_cli(["unfreeze", "--revoke-receipt", "/nonexistent"], out=out, err=err)
        self.assertEqual(code, 2)
        if opened:
            self.assertIs(mg.MIGRATE_REVOKE_RECEIPT_CLI_OPEN, True)
            self.assertIn("REVOKE_RECEIPT_REQUIRED", err.getvalue())
            self.assertNotIn("MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED", err.getvalue())
            return
        self.assertIs(mg.MIGRATE_REVOKE_RECEIPT_CLI_OPEN, False)
        self.assertIn("MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED", err.getvalue())
        self.assertNotIn("REVOKE_RECEIPT_REQUIRED", err.getvalue())
