"""DL-88 and DL-130: tail verification, formal backup archives and partial cleanup."""
import contextlib
import io
import json
import os
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import app
from deploy_local.py import backup_restore as br


def container_doc(service, image_id="sha256:aaa", status="exited"):
    return {
        "Name": "/" + service,
        "Id": "cid-" + service,
        "Image": image_id,
        "Config": {
            "Image": "mega2:" + service,
            "Labels": {br.COMPOSE_SERVICE_LABEL: service},
        },
        "RepoDigests": ["mega2@sha256:" + ("c" * 64)],
        "State": {"Status": status, "Running": status == "running"},
        "HostConfig": {"RestartPolicy": {"Name": "no", "MaximumRetryCount": 0}},
        "rollback_tag": "mega2-rollback/mega2/%s:tx-tail" % service,
        "rendered_compose_sha256": "d" * 64,
    }


def external_lock_state(databases=("mega2", "project"), roles=("mega2_app",)):
    return {
        "topology": "external",
        "mechanism": "revoke_connect",
        "lock_phase": "unmodified",
        "apply_order": list(databases),
        "orig_managed_db_acl": {db: ["admin=CTc/admin", "mega2_app=C/admin"] for db in databases},
        "orig_managed_db_settings": {db: [] for db in databases},
        "orig_role_connlimits": {role: 10 for role in set(roles) | {"admin"}},
        "orig_schema_table_acl": {
            db: [{
                "datname": db,
                "schema_name": "public",
                "table_name": None,
                "kind": None,
                "schema_acl": ["admin=U/admin"],
                "table_acl": None,
            }]
            for db in databases
        },
        "roles": list(roles),
        "maintenance_db": "postgres",
    }


class FakeDocker:
    def __init__(self, containers):
        self.containers = {}
        for doc in containers:
            stored = json.loads(json.dumps(doc))
            self.containers[stored["Id"]] = stored
            self.containers[stored["Name"].lstrip("/")] = stored
        self.calls = []

    def run(self, *args):
        argv = [str(part) for part in args]
        self.calls.append(argv)
        if argv[:1] == ["inspect"] and len(argv) == 2:
            doc = self.containers.get(argv[1])
            if doc is None:
                return 1, "", "no such container"
            return 0, json.dumps([doc]), ""
        return 1, "", "unsupported command"


class FakePg:
    def __init__(self, databases=("mega2", "project")):
        self.stats = {
            name: {
                "xact_commit": 100,
                "tup_inserted": 0,
                "tup_updated": 0,
                "tup_deleted": 0,
                "stats_reset": "2026-12-16 00:00:00+00",
            }
            for name in databases
        }
        self.executed = []
        self.queries = []

    def query(self, sql, params=()):
        self.queries.append((sql, tuple(params)))
        if "FROM pg_stat_database" in sql:
            name = params[0]
            if name not in self.stats:
                return []
            return [{"datname": name, **self.stats[name]}]
        return []

    def execute(self, sql, params=()):
        self.executed.append(sql)
        return 1


def make_tree(root, files):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        os.chmod(path, 0o600)
    return root


class TailVerificationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.bind_root = make_tree(root / "bind", {"data/a.txt": "alpha", "data/b.txt": "beta"})
        self.mega2_root = make_tree(root / "mega2", {"config.toml": "version = 1\n"})
        self.docs = [container_doc("mega2"), container_doc("web")]
        self.docker = FakeDocker(self.docs)
        self.lock = external_lock_state()
        self.fence = br.fence_state_document(
            "tx-tail",
            self.docs,
            self.lock,
            expected_services=("mega2", "web", "redis"),
        )
        self.pg = FakePg()

    def tearDown(self):
        self.tmp.cleanup()

    def baseline(self):
        return br.capture_tail_baseline(
            self.docker,
            self.fence,
            bind_root=self.bind_root,
            mega2_root=self.mega2_root,
            pg=self.pg,
            managed_dbs=["mega2", "project"],
        )

    def export(self, phase):
        return br.run_consistent_export(
            self.docker,
            self.fence,
            bind_root=self.bind_root,
            mega2_root=self.mega2_root,
            pg=self.pg,
            managed_dbs=["mega2", "project"],
            export_phase=phase,
        )

    def test_dl88_tail_check_reconfirms_container_three_field_digest(self):
        self.assertEqual(br.CONTAINER_DIGEST_FIELDS, ("id", "image_id", "status"))
        before = self.baseline()
        self.assertEqual(sorted(before["containers"]["records"]["mega2"]), ["id", "image_id", "status"])
        self.assertEqual(before["containers"]["records"]["web"]["id"], "cid-web")
        self.assertEqual(before["containers"]["records"]["redis"]["status"], "absent")
        self.assertTrue(br.tail_verification(before, self.baseline())["ok"])
        self.docker.containers["cid-mega2"]["State"]["Status"] = "running"
        self.docker.containers["mega2"]["State"]["Status"] = "running"
        with self.assertRaises(br.BackupError) as status:
            br.tail_verification(before, self.baseline())
        self.assertEqual(status.exception.code, "BACKUP_CONSISTENCY_VIOLATED")
        self.docker.containers["cid-mega2"]["State"]["Status"] = "exited"
        self.docker.containers["mega2"]["State"]["Status"] = "exited"
        self.docker.containers["cid-web"]["Image"] = "sha256:changed"
        self.docker.containers["web"]["Image"] = "sha256:changed"
        with self.assertRaises(br.BackupError) as image:
            br.tail_verification(before, self.baseline())
        self.assertEqual(image.exception.code, "BACKUP_CONSISTENCY_VIOLATED")
        self.assertNotEqual(before["containers"]["records"]["web"]["image_id"], "sha256:changed")

    def test_dl88_tail_check_reconfirms_the_bind_tree(self):
        before = self.baseline()
        (self.bind_root / "data" / "a.txt").write_text("changed", encoding="utf-8")
        with self.assertRaises(br.BackupError) as caught:
            br.tail_verification(before, self.baseline())
        self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_VIOLATED")
        (self.bind_root / "data" / "a.txt").write_text("alpha", encoding="utf-8")
        os.chmod(self.bind_root / "data" / "a.txt", 0o640)
        mode_after = self.baseline()
        self.assertNotEqual(before["bind_tree"]["digest"], mode_after["bind_tree"]["digest"])
        with self.assertRaises(br.BackupError) as mode:
            br.tail_verification(before, mode_after)
        self.assertEqual(mode.exception.code, "BACKUP_CONSISTENCY_VIOLATED")

    def test_dl88_tail_check_reconfirms_the_mega2_write_bits(self):
        before = self.baseline()
        os.chmod(self.mega2_root / "config.toml", 0o400)
        after = self.baseline()
        self.assertEqual(before["mega2_write_bits"]["modes"]["config.toml"], 0o200)
        self.assertEqual(after["mega2_write_bits"]["modes"]["config.toml"], 0)
        self.assertNotEqual(before["mega2_write_bits"]["digest"], after["mega2_write_bits"]["digest"])
        with self.assertRaises(br.BackupError) as caught:
            br.tail_verification(before, after)
        self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_VIOLATED")
        os.chmod(self.mega2_root, 0o500)
        root_after = self.baseline()
        self.assertNotEqual(before["mega2_write_bits"]["digest"], root_after["mega2_write_bits"]["digest"])
        os.chmod(self.mega2_root, 0o700)

    def test_dl88_tail_check_requires_zero_write_delta(self):
        before = self.baseline()
        self.pg.stats["project"]["tup_updated"] += 1
        delta = br.pg_stats_delta(before["pg_stats"], self.baseline()["pg_stats"])
        self.assertEqual(delta["write_delta"], 1)
        self.assertFalse(delta["ok"])
        with self.assertRaises(br.BackupError) as updated:
            br.tail_verification(before, self.baseline())
        self.assertEqual(updated.exception.code, "BACKUP_CONSISTENCY_VIOLATED")
        self.pg.stats["project"]["tup_updated"] = 0
        self.pg.stats["mega2"]["tup_inserted"] += 2
        with self.assertRaises(br.BackupError) as inserted:
            br.tail_verification(before, self.baseline())
        self.assertEqual(inserted.exception.code, "BACKUP_CONSISTENCY_VIOLATED")
        self.pg.stats["mega2"]["tup_inserted"] = 0
        self.pg.stats["mega2"]["tup_deleted"] += 1
        with self.assertRaises(br.BackupError) as deleted:
            br.tail_verification(before, self.baseline())
        self.assertEqual(deleted.exception.code, "BACKUP_CONSISTENCY_VIOLATED")

    def test_dl88_tail_check_allows_a_read_only_commit(self):
        before = self.baseline()
        self.pg.stats["project"]["xact_commit"] += 1
        after = self.baseline()
        self.assertTrue(br.tail_verification(before, after)["ok"])
        self.assertEqual(after["pg_stats"]["databases"]["project"]["xact_commit"], 101)
        self.assertEqual(br.pg_stats_delta(before["pg_stats"], after["pg_stats"])["write_delta"], 0)

    def test_dl88_tail_check_rejects_a_missing_or_incomplete_statistics_sample(self):
        before = self.baseline()
        empty = br.pg_stats_delta({"databases": {}}, before["pg_stats"], ["mega2", "project"])
        self.assertFalse(empty["ok"])
        self.assertIn("database_set", empty["drift"])
        partial = br.pg_stats_delta(before["pg_stats"], {"databases": {"mega2": before["pg_stats"]["databases"]["mega2"]}})
        self.assertFalse(partial["ok"])
        self.assertIn("project", partial["drift"])
        del self.pg.stats["project"]
        with self.assertRaises(br.BackupError) as missing:
            self.baseline()
        self.assertEqual(missing.exception.code, "BACKUP_CONSISTENCY_VIOLATED")
        self.assertIn("project", missing.exception.message)

    def test_dl88_tail_check_refuses_a_new_absent_service_and_a_vanished_container(self):
        before = self.baseline()
        appeared = container_doc("redis")
        self.docker.containers["redis"] = appeared
        self.docker.containers[appeared["Id"]] = appeared
        with self.assertRaises(br.BackupError) as present:
            self.baseline()
        self.assertEqual(present.exception.code, "BACKUP_CONSISTENCY_VIOLATED")
        self.assertIn("redis", present.exception.message)
        del self.docker.containers["redis"]
        del self.docker.containers[appeared["Id"]]
        del self.docker.containers["cid-web"]
        del self.docker.containers["web"]
        with self.assertRaises(br.BackupError) as vanished:
            br.tail_verification(before, self.baseline())
        self.assertEqual(vanished.exception.code, "BACKUP_CONSISTENCY_VIOLATED")
        self.assertIn("web", vanished.exception.message)

    def test_dl88_tail_check_records_root_modes_directories_and_symlinks(self):
        before = self.baseline()
        (self.bind_root / "empty").mkdir()
        self.assertNotEqual(before["bind_tree"]["digest"], self.baseline()["bind_tree"]["digest"])
        (self.bind_root / "empty").rmdir()
        os.chmod(self.bind_root, 0o500)
        self.assertNotEqual(before["bind_tree"]["digest"], self.baseline()["bind_tree"]["digest"])
        os.chmod(self.bind_root, 0o700)
        link = self.bind_root / "lnk"
        link.symlink_to(self.bind_root / "data" / "a.txt")
        entries = self.baseline()["bind_tree"]["entries"]
        self.assertTrue(any(item["type"] == "link" and item["path"] == "lnk" for item in entries))
        link.unlink()
        link.symlink_to(self.bind_root / "data" / "b.txt")
        with self.assertRaises(br.BackupError) as retarget:
            br.tail_verification(before, self.baseline())
        self.assertEqual(retarget.exception.code, "BACKUP_CONSISTENCY_VIOLATED")

    def test_dl88_tail_check_requires_stats_reset_to_stay_put(self):
        before = self.baseline()
        self.pg.stats["mega2"]["stats_reset"] = "2026-12-17 00:00:00+00"
        after = self.baseline()
        self.assertEqual(br.pg_stats_delta(before["pg_stats"], after["pg_stats"])["reset_changed"], ["mega2"])
        with self.assertRaises(br.BackupError) as caught:
            br.tail_verification(before, after)
        self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_VIOLATED")

    def test_dl88_redis_snapshot_is_complete_private_and_symlink_safe(self):
        empty = Path(self.tmp.name) / "redis-empty"
        empty.mkdir()
        with self.assertRaises(br.BackupError) as missing:
            br.redis_persistence_members(empty)
        self.assertEqual(missing.exception.code, "REDIS_PERSISTENCE_MISSING")
        linked = make_tree(Path(self.tmp.name) / "redis-link", {"dump.rdb": "RDB"})
        (linked / "appendonly.aof").symlink_to(linked / "dump.rdb")
        with self.assertRaises(br.BackupError) as symlink:
            br.redis_persistence_members(linked)
        self.assertEqual(symlink.exception.code, "ARCHIVE_SYMLINK")
        broken = Path(self.tmp.name) / "redis-aof"
        (broken / "appendonlydir").mkdir(parents=True)
        (broken / "appendonlydir" / "appendonly.aof.manifest").write_text(
            "file appendonly.aof.1.incr.aof seq 1 type i\n", encoding="utf-8"
        )
        with self.assertRaises(br.BackupError) as incomplete:
            br.redis_persistence_members(broken)
        self.assertEqual(incomplete.exception.code, "REDIS_PERSISTENCE_INCOMPLETE")
        redis = make_tree(
            Path(self.tmp.name) / "redis",
            {"dump.rdb": "RDB", "appendonlydir/appendonly.aof": "AOF"},
        )
        os.chmod(redis / "dump.rdb", 0o644)
        members = br.redis_persistence_members(redis)
        self.assertEqual([item["name"] for item in members], ["redis/appendonlydir/appendonly.aof", "redis/dump.rdb"])
        self.assertTrue(all(item["mode"] == 0o600 for item in members))
        destination = Path(self.tmp.name) / "backup.tar.gz"
        record = br.write_archive(destination, members)
        self.assertEqual(br.mode_of(destination), 0o600)
        self.assertEqual([item["name"] for item in record["members"]], ["redis/appendonlydir/appendonly.aof", "redis/dump.rdb"])

    def test_dl88_export_restores_preimages_when_the_tail_check_fails(self):
        def drift():
            self.pg.stats["project"]["tup_deleted"] += 2
            return {"written": 1}

        with self.assertRaises(br.BackupError) as caught:
            self.export(drift)
        self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_VIOLATED")
        grants = [sql for sql in self.pg.executed if sql.startswith("GRANT CONNECT") or sql.startswith("REVOKE CONNECT")]
        project_at = next(i for i, sql in enumerate(grants) if '"project"' in sql)
        mega_at = next(i for i, sql in enumerate(grants) if '"mega2"' in sql)
        self.assertLess(project_at, mega_at)
        self.assertTrue(any('GRANT CONNECT ON DATABASE "project"' in sql for sql in grants))
        self.assertTrue(any('GRANT CONNECT ON DATABASE "mega2"' in sql for sql in grants))
        restored_order = []
        for name in caught.exception.cleanup["restored"]["order"]:
            if name not in restored_order:
                restored_order.append(name)
        self.assertEqual(restored_order, ["project", "mega2"])

    def test_dl88_tail_failure_restores_preimages_in_reverse_apply_order(self):
        restored = br.restore_external_pg_after_tail_failure(self.pg, self.fence)
        restored_order = []
        for name in restored["order"]:
            if name not in restored_order:
                restored_order.append(name)
        self.assertEqual(restored_order, ["project", "mega2"])
        self.assertLess(
            next(i for i, sql in enumerate(self.pg.executed) if '"project"' in sql),
            next(i for i, sql in enumerate(self.pg.executed) if '"mega2"' in sql),
        )

    def test_dl88_empty_lock_state_is_refused_before_restore(self):
        fence = dict(self.fence)
        fence["external_pg_lock_state"] = {}
        with self.assertRaises(br.BackupError) as caught:
            br.restore_external_pg_after_tail_failure(self.pg, fence)
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_LOCK_STATE_MISSING")
        self.assertEqual(self.pg.executed, [])

    def test_dl88_restore_failure_keeps_the_tail_refusal_and_recovery_evidence(self):
        def drift():
            self.pg.stats["mega2"]["tup_updated"] += 1
            return {"written": 1}

        def broken(sql, params=()):
            raise RuntimeError("grant failed")

        self.pg.execute = broken
        with self.assertRaises(br.BackupError) as caught:
            self.export(drift)
        self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_VIOLATED")
        self.assertEqual(caught.exception.cleanup["restore"], "EXTERNAL_PG_RESTORE_PARTIAL")
        self.assertIn("grant failed", caught.exception.cleanup["restore_error"])
        self.assertIn("restore failed", caught.exception.message)


def restored_databases(order):
    unique = []
    for name in order:
        if name not in unique:
            unique.append(name)
    return unique


class FormalBackupCleanupTests(unittest.TestCase):
    setUp = TailVerificationTests.setUp
    tearDown = TailVerificationTests.tearDown
    baseline = TailVerificationTests.baseline

    def formal(self, archive, members=None, pg=None):
        return br.export_formal_backup(
            self.docker,
            self.fence,
            bind_root=self.bind_root,
            mega2_root=self.mega2_root,
            pg=self.pg if pg is None else pg,
            managed_dbs=["mega2", "project"],
            archive_path=archive,
            members=members,
        )

    def grant_sql(self):
        return [sql for sql in self.pg.executed if sql.startswith("GRANT CONNECT") or sql.startswith("REVOKE CONNECT")]

    def test_dl130_formal_archive_is_backup_and_includes_nested_runtime_files(self):
        nested = self.mega2_root / "sub" / "k.pem"
        nested.parent.mkdir(parents=True, exist_ok=True)
        nested.write_text("secret\n", encoding="utf-8")
        os.chmod(nested, 0o644)
        wider = self.mega2_root / "config.toml"
        os.chmod(wider, 0o640)
        members = br.runtime_members(self.mega2_root)
        self.assertEqual(
            [item["name"] for item in members],
            ["runtime/var-lib-mega2/config.toml", "runtime/var-lib-mega2/sub/k.pem"],
        )
        self.assertTrue(all(item["mode"] == 0o600 for item in members))
        destination = Path(self.tmp.name) / "formal.tar.gz"
        result = self.formal(destination)
        self.assertEqual(br.assert_bundle_kind(result["export"]), "backup")
        self.assertEqual(result["export"]["index"]["bundle_kind"], "backup")
        self.assertTrue(result["tail"]["ok"])
        self.assertEqual(br.mode_of(destination), 0o600)
        with tarfile.open(destination, "r:gz") as archive:
            stored = {item.name: item.mode for item in archive.getmembers() if item.name != "manifest.json"}
            index = json.loads(archive.extractfile("manifest.json").read())
        self.assertEqual(sorted(stored), ["runtime/var-lib-mega2/config.toml", "runtime/var-lib-mega2/sub/k.pem"])
        self.assertEqual(stored["runtime/var-lib-mega2/sub/k.pem"], 0o600)
        self.assertEqual(stored["runtime/var-lib-mega2/config.toml"], 0o600)
        self.assertEqual(index["bundle_kind"], "backup")
        with self.assertRaises(br.BackupError) as drill:
            br.assert_bundle_kind({"index": {"bundle_kind": "drill"}})
        self.assertEqual(drill.exception.code, "BUNDLE_KIND_MISMATCH")
        self.assertTrue(destination.exists())

    def test_dl130_runtime_symlink_is_refused(self):
        link = self.mega2_root / "lnk"
        link.symlink_to(self.mega2_root / "config.toml")
        with self.assertRaises(br.BackupError) as caught:
            br.runtime_members(self.mega2_root)
        self.assertEqual(caught.exception.code, "ARCHIVE_SYMLINK")
        destination = Path(self.tmp.name) / "refused.tar.gz"
        with self.assertRaises(br.BackupError) as exported:
            self.formal(destination)
        self.assertEqual(exported.exception.code, "ARCHIVE_SYMLINK")
        self.assertFalse(destination.exists())
        self.assertEqual(restored_databases(exported.exception.cleanup["restored"]["order"]), ["project", "mega2"])

    def test_dl130_tail_failure_deletes_the_partial_archive_and_restores_pg(self):
        destination = Path(self.tmp.name) / "partial.tar.gz"

        class DriftPg(FakePg):
            def __init__(self):
                super().__init__()
                self.samples = 0

            def query(self, sql, params=()):
                rows = super().query(sql, params)
                if "FROM pg_stat_database" in sql:
                    self.samples += 1
                    if self.samples > 2 and rows:
                        rows[0]["tup_inserted"] = 1
                        self.stats[params[0]]["tup_inserted"] = 1
                return rows

        drifting = DriftPg()
        with self.assertRaises(br.BackupError) as caught:
            self.formal(destination, pg=drifting)
        self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_VIOLATED")
        self.assertFalse(destination.exists())
        grants = [sql for sql in drifting.executed if sql.startswith("GRANT CONNECT") or sql.startswith("REVOKE CONNECT")]
        self.assertLess(
            next(i for i, sql in enumerate(grants) if '"project"' in sql),
            next(i for i, sql in enumerate(grants) if '"mega2"' in sql),
        )
        self.assertEqual(restored_databases(caught.exception.cleanup["restored"]["order"]), ["project", "mega2"])

    def test_dl130_finalize_export_deletes_archive_after_real_bind_drift(self):
        destination = Path(self.tmp.name) / "drift.tar.gz"
        before = self.baseline()
        br.write_archive(destination, br.runtime_members(self.mega2_root))
        self.assertTrue(destination.exists())
        (self.bind_root / "data" / "a.txt").write_text("changed", encoding="utf-8")
        with self.assertRaises(br.BackupError) as caught:
            br.finalize_export(before, self.baseline(), destination, self.pg, self.fence)
        self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_VIOLATED")
        self.assertFalse(destination.exists())
        grants = self.grant_sql()
        self.assertLess(
            next(i for i, sql in enumerate(grants) if '"project"' in sql),
            next(i for i, sql in enumerate(grants) if '"mega2"' in sql),
        )

    def test_dl130_fsync_failure_still_restores_preimages(self):
        destination = Path(self.tmp.name) / "fsync.tar.gz"
        br.write_archive(destination, br.runtime_members(self.mega2_root))
        with mock.patch.object(br.os, "fsync", side_effect=OSError("I/O error")):
            with self.assertRaises(OSError):
                br.abort_export(destination, self.pg, self.fence)
        self.assertFalse(destination.exists())
        grants = self.grant_sql()
        self.assertEqual(len(grants) >= 2, True)
        self.assertLess(
            next(i for i, sql in enumerate(grants) if '"project"' in sql),
            next(i for i, sql in enumerate(grants) if '"mega2"' in sql),
        )

    def test_dl130_unlink_failure_still_restores_preimages(self):
        destination = Path(self.tmp.name) / "locked" / "partial.tar.gz"
        destination.parent.mkdir()
        os.chmod(destination.parent, 0o700)
        br.write_archive(destination, br.runtime_members(self.mega2_root))
        os.chmod(destination.parent, 0o500)
        try:
            with self.assertRaises(OSError):
                br.abort_export(destination, self.pg, self.fence)
        finally:
            os.chmod(destination.parent, 0o700)
        self.assertTrue(destination.exists())
        grants = self.grant_sql()
        self.assertLess(
            next(i for i, sql in enumerate(grants) if '"project"' in sql),
            next(i for i, sql in enumerate(grants) if '"mega2"' in sql),
        )

    def test_dl130_symlink_archive_is_refused_and_pg_is_restored(self):
        target = Path(self.tmp.name) / "target.tar.gz"
        target.write_bytes(b"keep")
        destination = Path(self.tmp.name) / "symlink.tar.gz"
        destination.symlink_to(target)
        self.assertFalse(br.delete_partial_archive(Path(self.tmp.name) / "missing.tar.gz"))
        with self.assertRaises(br.BackupError) as caught:
            br.abort_export(destination, self.pg, self.fence)
        self.assertEqual(caught.exception.code, "ARCHIVE_SYMLINK")
        self.assertTrue(target.exists())
        self.assertEqual(target.read_bytes(), b"keep")
        grants = self.grant_sql()
        self.assertLess(
            next(i for i, sql in enumerate(grants) if '"project"' in sql),
            next(i for i, sql in enumerate(grants) if '"mega2"' in sql),
        )

    def test_dl130_abort_requires_lock_state(self):
        fence = dict(self.fence)
        fence["external_pg_lock_state"] = {}
        with self.assertRaises(br.BackupError) as caught:
            br.abort_export(Path(self.tmp.name) / "none.tar.gz", self.pg, fence)
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_LOCK_STATE_MISSING")
        self.assertEqual(self.pg.executed, [])

    def test_dl130_backup_cli_stays_closed_on_the_real_gate(self):
        self.assertIs(br.BACKUP_CLI_OPEN, False)
        self.assertEqual(br.gate_state(), {"backup": False, "backup verify": False})
        self.assertEqual(br.gate_refusal_code("backup"), "BACKUP_NOT_YET_ENABLED")
        self.assertEqual(app.evaluate_gate(["backup"]), "BACKUP_NOT_YET_ENABLED")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = br.main(["/nonexistent"])
        self.assertEqual(code, 78)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "BACKUP_NOT_YET_ENABLED")
        archive = Path(self.tmp.name) / "cli-must-not-write.tar.gz"
        app_err = io.StringIO()
        app_out = io.StringIO()
        rc = app.cli_main(["backup", str(archive.resolve())], stdout=app_out, stderr=app_err)
        self.assertEqual(rc, 78)
        self.assertEqual(json.loads(app_err.getvalue())["error"]["code"], "BACKUP_NOT_YET_ENABLED")
        self.assertFalse(archive.exists())
        closed_err = io.StringIO()
        closed_rc = app.cli_main(["backup"], stdout=io.StringIO(), stderr=closed_err)
        self.assertEqual(closed_rc, 78)
        self.assertEqual(json.loads(closed_err.getvalue())["error"]["code"], "BACKUP_NOT_YET_ENABLED")
