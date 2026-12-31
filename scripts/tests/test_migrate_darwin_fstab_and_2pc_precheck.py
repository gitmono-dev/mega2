"""DL-109: Darwin fstab/vifs/volume precheck and managed prepared transactions."""
import fcntl
import io
import json
import os
import shutil
import plistlib
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import migrator as mg
from deploy_local.py import platform_probe as pp
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_migrate_export_preflight as export_tests
from _darwin_fixture import use_fixture_darwin_etc

MANAGED_DBS = ("mega2", "views")
UUID = "11111111-2222-3333-4444-555555555555"
ROOT_UUID = "99999999-8888-7777-6666-555555555555"




def setUpModule():
    """No test may resolve, let alone unfreeze, a real deployment of this machine."""
    deploy = tempfile.mkdtemp()
    unittest.addModuleCleanup(shutil.rmtree, deploy, True)
    patcher = mock.patch.dict(os.environ, {"MEGA2_DEPLOY_DIR": deploy})
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


class FakeHost:
    """Scripted read-only Darwin host probes."""

    def __init__(self, answers=None):
        self.answers = list(answers or [])
        self.calls = []

    def run(self, argv):
        argv = [str(part) for part in argv]
        self.calls.append(argv)
        for needle, result in self.answers:
            if needle in " ".join(argv):
                return result(argv) if callable(result) else result
        return (1, "", "unsupported host command: %s" % " ".join(argv))

    def argvs(self):
        return [" ".join(argv) for argv in self.calls]


def volume_plist(uuid, mount_point):
    return plistlib.dumps({"VolumeUUID": uuid, "MountPoint": mount_point}).decode("utf-8")


class DarwinFstabAnd2PCPrecheckTests(unittest.TestCase):
    def make_etc(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        etc = Path(holder.name) / "etc"
        etc.mkdir()
        return etc

    def host_for(self, etc, uuid=UUID, mount="/Volumes/Data", ps_output="",
                 root_uuid=ROOT_UUID, root_mount="/", ps_rc=0, pgrep_rc=1):
        def host_answer(argv):
            text = " ".join(argv)
            if "diskutil" in text and "-plist" in text:
                target = argv[-1]
                if target == "/":
                    return (0, volume_plist(root_uuid, root_mount), "")
                if target == str(etc):
                    return (0, volume_plist(uuid, mount), "")
                return (0, volume_plist(uuid, mount), "")
            if text == "ps -axo comm=":
                return (ps_rc, ps_output, "ps failed" if ps_rc else "")
            if text == "pgrep -x vifs":
                return (pgrep_rc, "123\n" if pgrep_rc == 0 else "", "pgrep failed" if pgrep_rc > 1 else "")
            if text == "/sbin/mount":
                return (0, "mounted", "")
            return (1, "", "unsupported")

        return FakeHost([("", host_answer)])

    def test_dl109_darwin_requires_an_independent_etc_volume_uuid(self):
        etc = self.make_etc()
        good = self.host_for(etc)
        proof = mg.darwin_etc_volume_precheck(good, etc_path=str(etc), mounts=[str(etc)])
        self.assertEqual(proof["volume_uuid"], UUID)
        self.assertEqual(proof["mounts"][0]["mount_point"], "/Volumes/Data")
        self.assertEqual(proof["root_uuid"], ROOT_UUID)
        for kwargs in (
            {"uuid": "", "mount": "/Volumes/Data"},
            {"uuid": UUID, "mount": ""},
            {"uuid": UUID, "mount": "/"},
            {"uuid": UUID.upper(), "root_uuid": UUID, "root_mount": "/"},
            {"root_uuid": ""},
        ):
            host = self.host_for(etc, **kwargs)
            with self.assertRaises(mg.MigrateError) as ctx:
                mg.darwin_etc_volume_precheck(host, etc_path=str(etc), mounts=[str(etc)])
            self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.darwin_etc_volume_precheck(good, etc_path=str(etc), mounts=[])
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")

    def test_dl109_darwin_vifs_process_refuses_with_fstab_lock_busy(self):
        busy = FakeHost(answers=[("ps -axo comm=", (0, "/sbin/launchd\n/usr/sbin/vifs\n", ""))])
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.darwin_vifs_precheck(busy)
        self.assertEqual(ctx.exception.code, "FSTAB_LOCK_BUSY")
        quiet = FakeHost(answers=[("ps -axo comm=", (0, "/sbin/launchd\n", "")), ("pgrep", (1, "", ""))])
        self.assertEqual(mg.darwin_vifs_precheck(quiet), {"vifs": False})
        for host in (
            FakeHost(answers=[("ps -axo comm=", (1, "", "failed")), ("pgrep", (2, "", "failed"))]),
            FakeHost(answers=[("ps -axo comm=", (0, "", "")), ("pgrep", (127, "", "missing"))]),
            FakeHost(answers=[("ps -axo comm=", (0, "", "")), ("pgrep", (0, "", ""))]),
        ):
            with self.assertRaises(mg.MigrateError) as ctx:
                mg.darwin_vifs_precheck(host)
            self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")

    def test_dl109_probe_fstab_existence_never_opens_with_o_creat(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        missing = Path(holder.name) / "fstab"
        seen = []

        def guarded_open(path, flags, *args):
            seen.append((str(path), flags))
            self.assertFalse(bool(flags & os.O_CREAT))
            return os.open(path, flags, *args)

        existence = mg.probe_fstab_existence(str(missing))
        handle = mg.acquire_darwin_fstab_lock(str(missing), open_fn=guarded_open)
        self.assertEqual(existence, {"existed": False, "type": "absent"})
        self.assertFalse(handle["existed"])
        self.assertEqual(seen, [])

    def test_dl109_existing_fstab_is_held_by_no_follow_nonblocking_flock(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        fstab = Path(holder.name) / "fstab"
        fstab.write_text("# fstab\nUUID=AAA /srv apfs rw\n", encoding="utf-8")
        flags_seen = []
        flock_ops = []

        def capturing_open(path, flags, *args):
            flags_seen.append(flags)
            return os.open(path, flags, *args)

        def capturing_flock(fd, operation):
            flock_ops.append(operation)
            return fcntl.flock(fd, operation)

        handle = mg.acquire_darwin_fstab_lock(str(fstab), open_fn=capturing_open, flock=capturing_flock)
        self.addCleanup(mg.release_darwin_fstab_lock, handle)
        self.assertTrue(handle["existed"])
        self.assertTrue(flags_seen and flags_seen[0] & os.O_NOFOLLOW)
        self.assertFalse(flags_seen[0] & os.O_CREAT)
        self.assertEqual(flock_ops, [fcntl.LOCK_EX | fcntl.LOCK_NB])
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.acquire_darwin_fstab_lock(str(fstab))
        self.assertEqual(ctx.exception.code, "FSTAB_LOCK_BUSY")
        self.assertTrue(mg.verify_darwin_fstab_lock(handle)["consistent"])
        with open(str(fstab), "a", encoding="utf-8") as stream:
            stream.write("# edited out of band\n")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.verify_darwin_fstab_lock(handle)
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")

    def test_dl109_acquisition_rejects_replacement_and_closes_on_error(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        fstab = Path(holder.name) / "fstab"
        fstab.write_text("# original\n", encoding="utf-8")

        def swapping_open(path, flags, *args):
            os.replace(path, str(fstab) + ".swapped")
            with open(path, "w", encoding="utf-8") as stream:
                stream.write("# replacement\n")
            return os.open(path, flags, *args)

        with self.assertRaises(mg.MigrateError) as ctx:
            mg.acquire_darwin_fstab_lock(str(fstab), open_fn=swapping_open)
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        reacquired = mg.acquire_darwin_fstab_lock(str(fstab))
        mg.release_darwin_fstab_lock(reacquired)
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.verify_darwin_fstab_lock(reacquired)
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        calls = [0]

        def second_lstat_fails(path):
            calls[0] += 1
            if calls[0] == 1:
                return os.lstat(path)
            raise FileNotFoundError(path)

        with self.assertRaises(mg.MigrateError) as ctx:
            mg.acquire_darwin_fstab_lock(str(fstab), lstat=second_lstat_fails)
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        again = mg.acquire_darwin_fstab_lock(str(fstab))
        mg.release_darwin_fstab_lock(again)
        self.assertTrue(stat.S_ISREG(os.lstat(str(fstab)).st_mode))

    def test_dl109_replaced_fstab_is_refused_by_the_fstat_identity(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        fstab = Path(holder.name) / "fstab"
        fstab.write_text("# fstab\n", encoding="utf-8")
        handle = mg.acquire_darwin_fstab_lock(str(fstab))
        self.addCleanup(mg.release_darwin_fstab_lock, handle)
        fstab.unlink()
        fstab.write_text("# replacement\n", encoding="utf-8")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.verify_darwin_fstab_lock(handle)
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")

    def test_dl109_abnormal_fstab_file_type_refuses(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        link = Path(holder.name) / "fstab-link"
        os.symlink("/dev/null", link)
        for path, factory in (
            (link, lambda: None),
            (Path(holder.name) / "fstab-dir", lambda: (Path(holder.name) / "fstab-dir").mkdir()),
            (Path(holder.name) / "fstab-fifo", lambda: os.mkfifo(str(Path(holder.name) / "fstab-fifo"))),
        ):
            factory()
            with self.assertRaises(mg.MigrateError) as ctx:
                mg.probe_fstab_existence(str(path))
            self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
            with self.assertRaises(mg.MigrateError) as ctx:
                mg.acquire_darwin_fstab_lock(str(path))
            self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")

    def test_dl109_migrate_preflight_blocks_managed_prepared_xacts(self):
        pg = export_tests.FakePg([("FROM pg_prepared_xacts", [{"pending": 2}])])
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.assert_no_managed_prepared_xacts(pg, list(MANAGED_DBS))
        self.assertEqual(ctx.exception.code, "EXTERNAL_PG_PREPARED_XACTS_PRESENT")
        sql, params = pg.queries[0]
        self.assertIn("database = ANY(%s)", sql)
        self.assertEqual(params[0], list(MANAGED_DBS))

    def test_dl109_missing_prepared_count_is_unprovable(self):
        codes = []
        for answers in ([], [{"pending": None}], [{}], [{"pending": "bad"}], [{"pending": 0}, {"pending": 1}],
                        [{"pending": "0"}], [{"pending": False}], [{"pending": 0.0}], [{"pending": -1}]):
            pg = export_tests.FakePg([("FROM pg_prepared_xacts", answers)])
            with self.assertRaises(mg.MigrateError) as ctx:
                mg.assert_no_managed_prepared_xacts(pg, list(MANAGED_DBS))
            codes.append(ctx.exception.code)
            self.assertEqual(pg.queries[0][1][0], list(MANAGED_DBS))
        self.assertEqual(codes, ["BACKUP_CONSISTENCY_UNPROVABLE"] * 9)

    def test_dl109_unrelated_database_prepared_xacts_pass_through_full_preflight(self):
        pg = export_tests.FakePg([("FROM pg_prepared_xacts", [{"pending": 0}])])
        proof = mg.assert_no_managed_prepared_xacts(pg, list(MANAGED_DBS))
        self.assertEqual(proof["pending"], 0)
        self.assertEqual(proof["managed_dbs"], list(MANAGED_DBS))
        root = export_tests.TempRootMixin.make_root(self)
        self.addCleanup(lambda: None)
        pg = export_tests.FakePg(export_tests.standard_answers(prepared_xacts=0))
        result = mg.migrate_export_preflight(**export_tests.preflight_kwargs(root, pg=pg))
        self.assertEqual(result["prepared_xacts"]["pending"], 0)
        sql, params = [item for item in pg.queries if "FROM pg_prepared_xacts" in item[0]][0]
        self.assertIn("database = ANY(%s)", sql)
        self.assertEqual(params[0], list(MANAGED_DBS))
        self.assertNotIn(export_tests.UNRELATED_DB, params[0])

    def test_dl109_class_a_darwin_wires_vifs_fstab_and_lock(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        mount = Path(holder.name) / "mp"
        (mount / "data").mkdir(parents=True)
        etc = Path(holder.name) / "etc"
        use_fixture_darwin_etc(self, mg, etc)
        fstab = Path(holder.name) / "absent-fstab"
        host = self.host_for(etc)
        manifest = {
            "schema": mg.FREEZE_MANIFEST_SCHEMA,
            "project": "mega2",
            "mount_groups": {str(mount): ["data"]},
            "binds": [{"mount": str(mount), "src_path": str(mount / "data")}],
        }
        proof = mg.class_a_precheck(
            manifest, system="Darwin", host=host, fstab_path=str(fstab),
        )
        self.assertFalse(proof["platform"]["darwin"]["vifs"])
        self.assertFalse(proof["platform"]["lock"]["existed"])
        argvs = host.argvs()
        self.assertTrue(any(line.startswith("ps -axo comm=") for line in argvs))
        self.assertTrue(any(line == "pgrep -x vifs" for line in argvs))
        self.assertTrue(any("/usr/sbin/diskutil info -plist %s" % str(mount) == line for line in argvs))
        self.assertFalse(any("findmnt" in line or "systemctl" in line for line in argvs))
        busy_host = self.host_for(etc, ps_output="/usr/sbin/vifs\n")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.class_a_precheck(manifest, system="Darwin", host=busy_host, fstab_path=str(fstab))
        self.assertEqual(ctx.exception.code, "FSTAB_LOCK_BUSY")
        fifo = Path(holder.name) / "fifo"
        os.mkfifo(str(fifo))
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.class_a_precheck(manifest, system="Darwin", host=self.host_for(etc), fstab_path=str(fifo))
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")

    def test_dl109_cli_export_and_unfreeze_are_open_post_127(self):
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(mg.migrate_cli(["export", "--intent=drill"], out=out, err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "DRILL_CONSISTENT_SOURCE_REQUIRED")
        self.assertNotIn("MIGRATE_EXPORT_NOT_YET_ENABLED", err.getvalue())
        err = io.StringIO()
        self.assertEqual(mg.migrate_cli(["unfreeze"], out=out, err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_DRIVERS_REQUIRED")
        self.assertNotIn("MIGRATE_UNFREEZE_NOT_YET_ENABLED", err.getvalue())
        self.assertEqual(out.getvalue(), "")
        with mock.patch.object(mg, "MIGRATE_UNFREEZE_CLI_OPEN", False):
            err = io.StringIO()
            self.assertEqual(mg.migrate_cli(["unfreeze"], out=out, err=err), 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_UNFREEZE_NOT_YET_ENABLED")


class MigrateCliEntryTests(unittest.TestCase):
    """GC-06: the real installer routes both intents and unfreeze to their open refusals."""

    def test_dl109_deploy_local_migrate_export_is_wired(self):
        script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        env = export_tests.isolated_cli_env(self)
        proc = subprocess.run(
            [str(script), "--non-interactive", "migrate", "export", "--intent=cutover"],
            capture_output=True, text=True, check=False, env=env,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("CUTOVER_BUNDLE_REQUIRED", proc.stderr)
        self.assertNotIn("MIGRATE_CUTOVER_NOT_YET_ENABLED", proc.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)
        drill = subprocess.run(
            [str(script), "--non-interactive", "migrate", "export", "--intent=drill"],
            capture_output=True, text=True, check=False, env=env,
        )
        self.assertEqual(drill.returncode, 2)
        self.assertIn("DRILL_CONSISTENT_SOURCE_REQUIRED", drill.stderr)
        self.assertNotIn("MIGRATE_EXPORT_NOT_YET_ENABLED", drill.stderr)

    def test_dl109_deploy_local_migrate_unfreeze_is_wired(self):
        script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        proc = subprocess.run(
            [str(script), "--non-interactive", "migrate", "unfreeze"],
            capture_output=True, text=True, check=False, env=export_tests.isolated_cli_env(self),
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("MIGRATE_DRIVERS_REQUIRED", proc.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)
