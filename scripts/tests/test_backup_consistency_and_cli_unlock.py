"""DL-88 and DL-130: tail verification, bundle kind and partial archive cleanup."""
import contextlib
import io
import json
import os
import stat
import sys
import tarfile
import tempfile
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import backup_restore as br
from tests.test_backup_fence_and_isolation import backup_fixture


def container_doc(name, image_id="sha256:" + "mega2", running=True):
    return {
        "Name": "/" + name,
        "Id": "cid-" + name,
        "Image": image_id,
        "Config": {"Labels": {br.COMPOSE_SERVICE_LABEL: name}, "Image": "mega2:" + name},
        "RepoDigests": ["mega2@sha256:" + "c" * 64],
        "rollback_tag": "mega2-rollback/mega2/%s:tx-seed" % name,
        "rendered_compose_sha256": "d" * 64,
        "State": {
            "Status": "running" if running else "exited",
            "Running": running,
            "ExitCode": 0,
            "StartedAt": "2026-12-17T00:00:00Z",
        },
        "HostConfig": {"RestartPolicy": {"Name": "unless-stopped", "MaximumRetryCount": 0}},
        "RestartCount": 0,
    }


class FakeDocker:
    def __init__(self, containers=None):
        self.containers = {name: json.loads(json.dumps(doc)) for name, doc in (containers or {}).items()}
        self.calls = []

    def run(self, argv):
        argv = [str(part) for part in argv]
        self.calls.append(argv)
        if argv[0] == "inspect" and len(argv) == 2:
            for name, doc in self.containers.items():
                if argv[1] in (name, doc["Id"]):
                    return 0, json.dumps([doc]), ""
            return 1, "", "no such container"
        if argv[0] == "ps":
            return 0, "", ""
        if argv[0] in ("compose", "update", "stop", "start", "tag", "volume", "rm"):
            return 0, "", ""
        if argv[0] == "image" and argv[1] == "inspect":
            return 0, "[]", ""
        return 1, "", "unsupported command"


class FakePg:
    """Statistics rows that a test can advance between `t0` and `t1`."""

    def __init__(self, databases=("mega2", "project"), preimage=None):
        self.stats = {
            name: {
                "xact_commit": 100,
                "tup_inserted": 0,
                "tup_updated": 0,
                "tup_deleted": 0,
                "stats_reset": "2026-12-16 00:00:00+00",
            } for name in databases
        }
        self.preimage = dict(preimage or {name: None for name in databases})
        self.executed = []
        self.queries = []

    def query(self, sql, params=()):
        self.queries.append((sql, tuple(params)))
        if "FROM pg_stat_database" in sql:
            name = params[0]
            if name not in self.stats:
                return []
            return [{"datname": name, **self.stats[name]}]
        if "FROM pg_database WHERE datname = %s" in sql:
            name = params[0]
            return [{"datname": name, "datacl": self.preimage.get(name)}]
        return []

    def execute(self, sql, params=()):
        self.executed.append(sql)
        return 1


def make_tree(root, files):
    root = Path(root)
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        os.chmod(path, 0o600)
    return root


class TailVerificationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.bind_root = make_tree(root / "bind", {"data/a.txt": "alpha", "data/b.txt": "beta"})
        self.mega2_root = make_tree(root / "mega2", {"config.toml": "version = 1"})
        os.chmod(self.mega2_root / "config.toml", 0o600)
        self.docker = FakeDocker(containers={"mega2": container_doc("mega2")})
        self.fence = backup_fixture(
            "tx-tail",
            [container_doc("mega2")],
            {"apply_order": ["mega2", "project"], "preimage": {"mega2": None, "project": None}},
        )
        self.pg = FakePg()

    def baseline(self):
        return br.capture_tail_baseline(
            self.docker,
            self.fence,
            bind_root=self.bind_root,
            mega2_root=self.mega2_root,
            pg=self.pg,
            managed_dbs=["mega2", "project"],
        )

    def test_dl88_tail_check_reconfirms_container_three_field_digest(self):
        before = self.baseline()
        after = self.baseline()
        self.assertEqual(sorted(before["containers"]["records"]["mega2"]), sorted(br.CONTAINER_DIGEST_FIELDS))
        self.assertTrue(br.tail_verification(before, after)["ok"])
        self.docker.containers["mega2"]["State"]["Status"] = "exited"
        drifted = self.baseline()
        self.assertNotEqual(before["containers"]["digest"], drifted["containers"]["digest"])
        with self.assertRaises(br.BackupError) as caught:
            br.tail_verification(before, drifted)
        self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_VIOLATED")

    def test_dl88_tail_check_reconfirms_the_bind_tree(self):
        before = self.baseline()
        (self.bind_root / "data" / "a.txt").write_text("changed", encoding="utf-8")
        after = self.baseline()
        with self.assertRaises(br.BackupError) as caught:
            br.tail_verification(before, after)
        self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_VIOLATED")
        self.assertNotEqual(before["bind_tree"]["digest"], after["bind_tree"]["digest"])

    def test_dl88_tail_check_reconfirms_the_mega2_write_bits(self):
        before = self.baseline()
        os.chmod(self.mega2_root / "config.toml", 0o620)
        after = self.baseline()
        self.assertNotEqual(before["mega2_write_bits"]["digest"], after["mega2_write_bits"]["digest"])
        with self.assertRaises(br.BackupError) as caught:
            br.tail_verification(before, after)
        self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_VIOLATED")

    def test_dl88_tail_check_requires_zero_write_delta(self):
        before = self.baseline()
        self.pg.stats["project"]["tup_updated"] += 1
        after = self.baseline()
        delta = br.pg_stats_delta(before["pg_stats"], after["pg_stats"])
        self.assertEqual(delta["write_delta"], 1)
        self.assertFalse(delta["ok"])
        with self.assertRaises(br.BackupError) as caught:
            br.tail_verification(before, after)
        self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_VIOLATED")

    def test_dl88_tail_check_allows_a_read_only_commit(self):
        before = self.baseline()
        self.pg.stats["project"]["xact_commit"] += 1
        after = self.baseline()
        self.assertTrue(br.tail_verification(before, after)["ok"])

    def test_dl88_tail_check_rejects_a_missing_statistics_row(self):
        before = self.baseline()
        delta = br.pg_stats_delta(before["pg_stats"], {"databases": {}})
        self.assertFalse(delta["ok"])
        self.assertIn("mega2", delta["drift"])

    def test_dl88_tail_check_refuses_a_new_absent_service(self):
        self.fence["services"]["redis"] = br.absent_service_snapshot("redis")
        self.fence["absent_services"] = ["redis"]
        before = self.baseline()
        self.docker.containers["redis"] = container_doc("redis")
        with self.assertRaises(br.BackupError) as caught:
            self.baseline()
        self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_VIOLATED")
        self.assertIsNotNone(before)

    def test_dl88_uncertain_absence_is_a_violation_not_an_absence(self):
        self.fence["services"]["redis"] = br.absent_service_snapshot("redis")
        self.fence["absent_services"] = ["redis"]
        self.assertEqual(self.baseline()["containers"]["records"]["redis"]["status"], "absent")
        original = self.docker.run
        for broken in ("ps", "inspect"):
            def run(argv, broken=broken, **kwargs):
                if argv[0] == broken and "cid-mega2" not in argv:
                    return 1, "", "Cannot connect to the Docker daemon at unix:///var/run/docker.sock"
                return original(argv, **kwargs)

            self.docker.run = run
            with self.subTest(broken=broken), self.assertRaises(br.BackupError) as caught:
                self.baseline()
            self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_VIOLATED")
            self.assertIn("could not be confirmed", str(caught.exception))

    def test_dl88_compose_qualified_appearance_is_found_in_the_recorded_project(self):
        self.fence["services"]["redis"] = br.absent_service_snapshot("redis")
        self.fence["absent_services"] = ["redis"]
        self.fence["project"] = "site-b"
        raw = container_doc("redis")
        raw["Name"] = "/site-b-redis-1"
        raw["Config"]["Labels"] = {
            "com.docker.compose.project": "site-b", "com.docker.compose.service": "redis",
        }
        self.docker.containers["site-b-redis-1"] = raw
        original = self.docker.run

        def run(argv, **kwargs):
            if argv[0] == "ps":
                return 0, raw["Id"] + "\n" if any("project=site-b" in str(part) for part in argv) else "", ""
            if list(argv[:2]) == ["inspect", raw["Id"]]:
                return 0, json.dumps([raw]), ""
            return original(argv, **kwargs)

        self.docker.run = run
        with self.assertRaises(br.BackupError) as caught:
            self.baseline()
        self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_VIOLATED")
        self.assertIn("appeared after the baseline", str(caught.exception))

    def test_dl88_tail_check_records_root_modes_and_new_directories(self):
        before = self.baseline()
        (self.bind_root / "empty").mkdir()
        self.assertNotEqual(before["bind_tree"]["digest"], self.baseline()["bind_tree"]["digest"])
        os.chmod(self.mega2_root, 0o500)
        self.assertNotEqual(before["mega2_write_bits"]["digest"], self.baseline()["mega2_write_bits"]["digest"])
        os.chmod(self.mega2_root, 0o700)

    def test_dl88_tail_check_records_symlinks(self):
        before = self.baseline()
        (self.bind_root / "lnk").symlink_to(self.bind_root / "data" / "a.txt")
        entries = self.baseline()["bind_tree"]["entries"]
        self.assertTrue(any(item["type"] == "link" for item in entries))
        self.assertNotEqual(before["bind_tree"]["digest"], self.baseline()["bind_tree"]["digest"])

    def test_dl88_empty_redis_snapshot_is_refused(self):
        root = Path(self.tmp.name) / "redis-empty"
        root.mkdir()
        with self.assertRaises(br.BackupError) as caught:
            br.redis_persistence_members(root)
        self.assertEqual(caught.exception.code, "REDIS_PERSISTENCE_MISSING")

    def test_dl88_symlinked_member_is_refused(self):
        root = make_tree(Path(self.tmp.name) / "redis-link", {"dump.rdb": "RDB"})
        (root / "appendonly.aof").symlink_to(root / "dump.rdb")
        with self.assertRaises(br.BackupError) as caught:
            br.redis_persistence_members(root)
        self.assertEqual(caught.exception.code, "ARCHIVE_SYMLINK")

    def test_dl88_export_restores_preimages_on_tail_failure(self):
        self.pg.preimage["mega2"] = ["=Tc/owner"]
        state = br.lock_external_pg(
            self.pg, ["mega2", "project"], ["mega2_app"], ["mega2", "project"], maintenance_db="postgres"
        )
        fence = backup_fixture("tx-tail-fail", [container_doc("mega2")], state)
        self.pg.executed.clear()

        def drift():
            self.pg.stats["project"]["tup_deleted"] += 2
            return {"written": 1}

        with self.assertRaises(br.BackupError) as caught:
            br.run_consistent_export(
                self.docker,
                fence,
                bind_root=self.bind_root,
                mega2_root=self.mega2_root,
                pg=self.pg,
                managed_dbs=["mega2", "project"],
                export_phase=drift,
            )
        self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_VIOLATED")
        self.assertEqual(
            self.pg.executed,
            ['GRANT CONNECT ON DATABASE "project" TO PUBLIC', 'GRANT CONNECT ON DATABASE "mega2" TO PUBLIC'],
        )

    def test_dl88_tail_check_requires_stats_reset_to_stay_put(self):
        before = self.baseline()
        self.pg.stats["mega2"]["stats_reset"] = "2026-12-17 00:00:00+00"
        after = self.baseline()
        self.assertEqual(br.pg_stats_delta(before["pg_stats"], after["pg_stats"])["reset_changed"], ["mega2"])
        with self.assertRaises(br.BackupError) as caught:
            br.tail_verification(before, after)
        self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_VIOLATED")

    def test_dl131_never_reset_statistics_are_compared_like_any_value(self):
        self.pg.stats["mega2"]["stats_reset"] = None
        before = self.baseline()
        self.assertIsNone(before["pg_stats"]["databases"]["mega2"]["stats_reset"])
        unchanged = br.pg_stats_delta(before["pg_stats"], self.baseline()["pg_stats"])
        self.assertEqual((unchanged["reset_changed"], unchanged["drift"]), ([], []))
        self.pg.stats["mega2"]["stats_reset"] = "2026-12-17 00:00:00+00"
        after = self.baseline()
        for pair in ((before, after), (after, before)):
            self.assertEqual(br.pg_stats_delta(pair[0]["pg_stats"], pair[1]["pg_stats"])["reset_changed"], ["mega2"])
            with self.assertRaises(br.BackupError) as caught:
                br.tail_verification(*pair)
            self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_VIOLATED")
        del self.pg.stats["mega2"]["stats_reset"]
        with self.assertRaises(br.BackupError):
            self.baseline()

    def test_dl88_tail_failure_restores_preimages_in_reverse_apply_order(self):
        self.pg.preimage["mega2"] = ["=Tc/owner"]
        state = br.lock_external_pg(
            self.pg, ["mega2", "project"], ["mega2_app"], ["mega2", "project"], maintenance_db="postgres"
        )
        self.pg.executed.clear()
        fence = backup_fixture("tx-tail-restore", [container_doc("mega2")], state)
        restored = br.restore_external_pg_after_tail_failure(self.pg, fence)
        self.assertEqual(restored["order"], ["project", "mega2"])
        self.assertEqual(
            self.pg.executed,
            ['GRANT CONNECT ON DATABASE "project" TO PUBLIC', 'GRANT CONNECT ON DATABASE "mega2" TO PUBLIC'],
        )

    def test_dl88_archive_includes_the_redis_persistence_snapshot(self):
        redis = make_tree(Path(self.tmp.name) / "redis", {"dump.rdb": "RDB", "appendonlydir/appendonly.aof": "AOF"})
        destination = Path(self.tmp.name) / "backup.tar.gz"
        record = br.write_archive(destination, br.redis_persistence_members(redis))
        names = [item["name"] for item in record["members"]]
        self.assertEqual(names, ["redis/appendonlydir/appendonly.aof", "redis/dump.rdb"])
        self.assertTrue(all(item["mode"] == 0o600 for item in record["members"]))
        self.assertEqual(br.mode_of(destination), 0o600)


class ExternalOnlyPublicBackupTests(unittest.TestCase):
    """DL-88/DL-67: the public handler of a site with no PostgreSQL of its own."""

    def backup(self, *, drift=False, postgres=False, pgdata=False, dry_run=False):
        from tests.test_backup_2pc_and_physical_identity import BackupRunTests
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        os.chmod(tmp.name, 0o700)
        site = BackupRunTests("external_only")
        site.tmp = tmp
        drivers, docker, pg, archive, clients, state = site.external_only()
        if drift:
            state["on_dump"] = lambda _name: pg.stats.update(tup_updated=pg.stats["tup_updated"] + 1)
        if postgres:
            docker.containers["postgres"] = container_doc("postgres")
            docker.containers["postgres"]["Config"]["Labels"]["com.docker.compose.project"] = "mega2"
        env = {
            "MEGA_BACKUP_PG_DSN": drivers["external_pg_dsn"], "MEGA_BACKUP_MANAGED_DBS": "mega2,project",
            "MEGA_BACKUP_MANAGED_ROLES": "mega2_app", "MEGA_BACKUP_MAINTENANCE_DB": "postgres",
            "MEGA_BACKUP_REDIS_DIR": str(drivers["redis_dir"]), "MEGA_BACKUP_RUSTFS_DIR": str(drivers["rustfs_dir"]),
            "MEGA_BACKUP_BIND_ROOT": str(drivers["bind_root"]), "MEGA_BACKUP_MEGA2_ROOT": str(drivers["mega2_root"]),
            "MEGA_BACKUP_MANIFEST": drivers["manifest_path"], "MEGA_BACKUP_ANCHOR_IMAGE": drivers["anchor_image"],
            "HOME": tmp.name, "PATH": os.environ["PATH"],
            "MEGA2_LOCAL_AUTHORITY_DIR": os.environ["MEGA2_LOCAL_AUTHORITY_DIR"],
        }
        if pgdata:
            env["MEGA_BACKUP_PGDATA"] = str(Path(tmp.name) / "pgdata")
        with mock.patch.dict(os.environ, env, clear=True):
            bundle = br.site_drivers()
        self.assertEqual(bundle["pgdata"], env.get("MEGA_BACKUP_PGDATA"))
        # Only the programs behind the real bundle are replaced.
        for key in ("docker", "pg", "connect", "authority_root", "fence_state", "tx_id"):
            bundle[key] = drivers[key]
        out, err = io.StringIO(), io.StringIO()
        code = br.cli((["--dry-run"] if dry_run else []) + [str(archive)], out=out, err=err, drivers=bundle)
        return code, out.getvalue() if code == 0 or dry_run else json.loads(err.getvalue())["error"], docker, pg, archive, clients

    def assert_untouched(self, docker, pg, archive):
        self.assertEqual([call for call in docker.calls if call[0] in ("tag", "update", "stop", "start")], [])
        self.assertEqual(pg.executed, [])
        self.assertFalse(archive.exists())

    def test_dl88_public_backup_without_local_pgdata_or_container(self):
        code, out, docker, pg, archive, clients = self.backup()
        self.assertEqual(code, 0, out)
        with tarfile.open(archive, "r:gz") as packed:
            self.assertLessEqual({"pg/mega2.export", "pg/project.export"}, set(packed.getnames()))
        self.assertEqual(len([argv for argv, _kwargs in clients if "pg_dump" in argv]), 2)
        self.assertEqual(len([sql for sql in pg.executed if sql.startswith("GRANT CONNECT")]), 2)
        self.assertTrue(docker.containers["mega2"]["State"]["Running"])
        self.assertFalse(docker.containers["rustfs"]["State"]["Running"])

    def test_dl88_public_backup_refuses_drift_and_restores_the_site(self):
        code, error, docker, pg, archive, _clients = self.backup(drift=True)
        self.assertEqual((code, error["code"]), (2, "BACKUP_CONSISTENCY_VIOLATED"))
        self.assertFalse(archive.exists())
        self.assertEqual(len([sql for sql in pg.executed if sql.startswith("REVOKE CONNECT")]), 2)
        self.assertEqual(len([sql for sql in pg.executed if sql.startswith("GRANT CONNECT")]), 2)
        self.assertTrue(docker.containers["mega2"]["State"]["Running"])
        self.assertEqual(docker.containers["mega2"]["HostConfig"]["RestartPolicy"]["Name"], "unless-stopped")
        self.assertEqual(docker.tags, {})

    def test_dl88_local_sources_keep_their_checks(self):
        for options in ({"postgres": True}, {"pgdata": True}):
            with self.subTest(options=options):
                code, error, docker, pg, archive, clients = self.backup(**options)
                self.assertEqual((code, error["code"]), (2, "BACKUP_EXPORTER_UNAVAILABLE"))
                self.assertEqual(clients, [])
                self.assert_untouched(docker, pg, archive)

    def test_dl88_dry_run_accepts_the_external_topology(self):
        for options, accepted in (({}, True), ({"postgres": True}, False)):
            _code, out, docker, pg, archive, _clients = self.backup(dry_run=True, **options)
            payload = json.loads(out[out.index("{"):])
            checks = {item["check"]: item["ok"] for item in payload["preflight"]["checks"]}
            self.assertEqual(checks["export_sources"], accepted, out)
            self.assert_untouched(docker, pg, archive)


class ArchiveCleanupAndGateTests(unittest.TestCase):
    """DL-130 cases; the DL-88 setUp and helpers are reused, not re-run."""

    setUp = TailVerificationTests.setUp
    tearDown = TailVerificationTests.tearDown
    baseline = TailVerificationTests.baseline

    def test_dl130_abort_deletes_archive_and_restores_on_real_drift(self):
        state = br.lock_external_pg(
            self.pg, ["mega2", "project"], ["mega2_app"], ["mega2", "project"], maintenance_db="postgres"
        )
        self.pg.executed.clear()
        before = self.baseline()
        destination = Path(self.tmp.name) / "partial.tar.gz"
        redis = make_tree(Path(self.tmp.name) / "redis2", {"dump.rdb": "RDB"})
        br.write_archive(destination, br.redis_persistence_members(redis))
        self.pg.stats["project"]["tup_inserted"] += 1
        after = self.baseline()
        with self.assertRaises(br.BackupError) as caught:
            br.finalize_export(before, after, destination, self.pg, {"external_pg_lock_state": state})
        self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_VIOLATED")
        self.assertFalse(destination.exists())
        self.assertEqual(
            self.pg.executed,
            ['GRANT CONNECT ON DATABASE "project" TO PUBLIC', 'GRANT CONNECT ON DATABASE "mega2" TO PUBLIC'],
        )

    def test_dl130_cleanup_failure_still_restores_preimages(self):
        state = br.lock_external_pg(
            self.pg, ["mega2", "project"], ["mega2_app"], ["mega2", "project"], maintenance_db="postgres"
        )
        self.pg.executed.clear()
        destination = Path(self.tmp.name) / "symlink.tar.gz"
        target = Path(self.tmp.name) / "target.tar.gz"
        target.write_bytes(b"x")
        destination.symlink_to(target)
        with self.assertRaises(br.BackupError) as caught:
            br.abort_export(destination, self.pg, {"external_pg_lock_state": state})
        self.assertEqual(caught.exception.code, "ARCHIVE_SYMLINK")
        self.assertEqual(len(self.pg.executed), 2)
        self.assertTrue(target.exists())

    def test_dl130_abort_requires_lock_state(self):
        with self.assertRaises(br.BackupError) as caught:
            br.abort_export(Path(self.tmp.name) / "none.tar.gz", self.pg, {})
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_LOCK_STATE_MISSING")

    def test_dl130_archive_kind_and_runtime_mode_are_read_back(self):
        runtime = make_tree(Path(self.tmp.name) / "runtime", {"nested/config.toml": "version = 1"})
        os.chmod(runtime / "nested" / "config.toml", 0o644)
        destination = Path(self.tmp.name) / "formal.tar.gz"
        record = br.write_archive(
            destination,
            br.redis_persistence_members(make_tree(Path(self.tmp.name) / "redis3", {"dump.rdb": "RDB"}))
            + br.runtime_members(runtime),
        )
        self.assertEqual(br.assert_bundle_kind(record), "backup")
        drill = {"index": {"bundle_kind": "drill"}}
        with self.assertRaises(br.BackupError) as caught:
            br.assert_bundle_kind(drill)
        self.assertEqual(caught.exception.code, "BUNDLE_KIND_MISMATCH")
        with tarfile.open(destination, "r:gz") as archive:
            names = {item.name: item.mode for item in archive.getmembers()}
        self.assertEqual(names["runtime/var-lib-mega2/nested/config.toml"], 0o600)
        self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o600)
        with tarfile.open(destination, "r:gz") as archive:
            index = json.loads(archive.extractfile("manifest.json").read())
        self.assertEqual(index["bundle_kind"], "backup")
        self.assertEqual(len(record["members"]), 2)

    def test_dl88_empty_lock_state_is_refused_before_restore(self):
        fence = dict(self.fence)
        fence["external_pg_lock_state"] = {}
        with self.assertRaises(br.BackupError) as caught:
            br.restore_external_pg_after_tail_failure(self.pg, fence)
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_LOCK_STATE_MISSING")
        self.assertEqual(self.pg.executed, [])

    def test_dl88_restore_failure_keeps_the_tail_refusal_and_recovery_evidence(self):
        state = br.lock_external_pg(
            self.pg, ["mega2", "project"], ["mega2_app"], ["mega2", "project"], maintenance_db="postgres"
        )
        fence = backup_fixture("tx-tail-restore-fail", [container_doc("mega2")], state)
        self.pg.executed.clear()

        def drift():
            self.pg.stats["mega2"]["tup_updated"] += 1
            return {"written": 1}

        def broken(sql, params=()):
            raise RuntimeError("grant failed")

        self.pg.execute = broken
        with self.assertRaises(br.BackupError) as caught:
            br.run_consistent_export(
                self.docker,
                fence,
                bind_root=self.bind_root,
                mega2_root=self.mega2_root,
                pg=self.pg,
                managed_dbs=["mega2", "project"],
                export_phase=drift,
            )
        self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_VIOLATED")
        self.assertEqual(caught.exception.cleanup["restore"], "EXTERNAL_PG_RESTORE_PARTIAL")
        self.assertIn("grant failed", caught.exception.cleanup["restore_error"])
        self.assertIn("restore failed", str(caught.exception))

    def test_dl88_tail_check_refuses_a_vanished_container(self):
        before = self.baseline()
        del self.docker.containers["mega2"]
        with self.assertRaises(br.BackupError) as vanished:
            br.tail_verification(before, self.baseline())
        self.assertEqual(vanished.exception.code, "BACKUP_CONSISTENCY_VIOLATED")
        self.assertIn("mega2", str(vanished.exception))

    def test_dl88_tail_check_rejects_an_incomplete_statistics_sample(self):
        before = self.baseline()
        partial = br.pg_stats_delta(
            before["pg_stats"],
            {"databases": {"mega2": before["pg_stats"]["databases"]["mega2"]}},
        )
        self.assertFalse(partial["ok"])
        self.assertIn("project", partial["drift"])
        del self.pg.stats["project"]
        with self.assertRaises(br.BackupError) as missing:
            self.baseline()
        self.assertEqual(missing.exception.code, "BACKUP_CONSISTENCY_VIOLATED")

    def test_dl88_redis_aof_manifest_without_its_increment_is_refused(self):
        broken = Path(self.tmp.name) / "redis-aof"
        (broken / "appendonlydir").mkdir(parents=True)
        (broken / "appendonlydir" / "appendonly.aof.manifest").write_text(
            "file appendonly.aof.1.incr.aof seq 1 type i\n", encoding="utf-8"
        )
        with self.assertRaises(br.BackupError) as incomplete:
            br.redis_persistence_members(broken)
        self.assertEqual(incomplete.exception.code, "REDIS_PERSISTENCE_INCOMPLETE")

    def test_dl130_runtime_symlink_is_refused(self):
        link = self.mega2_root / "lnk"
        link.symlink_to(self.mega2_root / "config.toml")
        with self.assertRaises(br.BackupError) as caught:
            br.runtime_members(self.mega2_root)
        self.assertEqual(caught.exception.code, "ARCHIVE_SYMLINK")

    def test_dl130_finalize_export_deletes_archive_after_real_bind_drift(self):
        state = br.lock_external_pg(
            self.pg, ["mega2", "project"], ["mega2_app"], ["mega2", "project"], maintenance_db="postgres"
        )
        self.pg.executed.clear()
        destination = Path(self.tmp.name) / "drift.tar.gz"
        before = self.baseline()
        br.write_archive(destination, br.runtime_members(self.mega2_root))
        (self.bind_root / "data" / "a.txt").write_text("changed", encoding="utf-8")
        with self.assertRaises(br.BackupError) as caught:
            br.finalize_export(before, self.baseline(), destination, self.pg, {"external_pg_lock_state": state})
        self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_VIOLATED")
        self.assertFalse(destination.exists())
        self.assertEqual(
            self.pg.executed,
            ['GRANT CONNECT ON DATABASE "project" TO PUBLIC', 'GRANT CONNECT ON DATABASE "mega2" TO PUBLIC'],
        )

    def test_dl130_fsync_failure_still_restores_preimages(self):
        state = br.lock_external_pg(
            self.pg, ["mega2", "project"], ["mega2_app"], ["mega2", "project"], maintenance_db="postgres"
        )
        self.pg.executed.clear()
        destination = Path(self.tmp.name) / "fsync.tar.gz"
        br.write_archive(destination, br.runtime_members(self.mega2_root))
        original = br.os.fsync

        def boom(fd):
            raise OSError("I/O error")

        br.os.fsync = boom
        try:
            with self.assertRaises(OSError):
                br.abort_export(destination, self.pg, {"external_pg_lock_state": state})
        finally:
            br.os.fsync = original
        self.assertFalse(destination.exists())
        self.assertEqual(len(self.pg.executed) >= 2, True)

    def test_dl130_unlink_failure_still_restores_preimages(self):
        state = br.lock_external_pg(
            self.pg, ["mega2", "project"], ["mega2_app"], ["mega2", "project"], maintenance_db="postgres"
        )
        self.pg.executed.clear()
        destination = Path(self.tmp.name) / "locked" / "partial.tar.gz"
        destination.parent.mkdir()
        os.chmod(destination.parent, 0o700)
        br.write_archive(destination, br.runtime_members(self.mega2_root))
        os.chmod(destination.parent, 0o500)
        try:
            with self.assertRaises(OSError):
                br.abort_export(destination, self.pg, {"external_pg_lock_state": state})
        finally:
            os.chmod(destination.parent, 0o700)
        self.assertTrue(destination.exists())
        self.assertEqual(len(self.pg.executed) >= 2, True)

    def test_dl130_cli_gate_is_the_real_flag(self):
        # DL-131 opens `backup`; DL-115 opens `backup verify`.
        self.assertIs(br.BACKUP_CLI_OPEN, True)
        self.assertEqual(br.gate_state(), {"backup": True, "backup verify": True, "restore": True})
        self.assertIsNone(br.gate_refusal_code("backup"))
        self.assertIsNone(br.gate_refusal_code("backup verify"))
        out = io.StringIO()
        code = br.cli(["--dry-run"], out=out)
        self.assertEqual(code, 0)
        self.assertIn(br.DRY_RUN_MARKER, out.getvalue())
        from deploy_local.py import app
        self.assertIsNone(app.evaluate_gate(["backup"]))


if __name__ == "__main__":
    unittest.main()
