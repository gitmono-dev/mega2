"""DL-95: `drill-runs` ledger, `flock`/`owner_pid` keep-alive `drill-cleanup`,
`--drill-policy destroy|retain` and the opened `--intent=drill` / `drill-cleanup` entries."""
import fcntl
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
from deploy_local.py import migrator as mg

PASSPHRASE = b"drill-passphrase"
KDF_ITERS = 600000


def drill_tar(files):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, data in sorted(files.items()):
            payload = data.encode("utf-8")
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            info.mode = 0o600
            archive.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


def drill_archive(path, files, generation=3):
    envelope = mg.seal_bundle(
        plaintext=drill_tar(files), passphrase=PASSPHRASE, master_salt=b"m" * 16, enc_salt=b"e" * 8,
        header_fields={"bundle_kind": "drill", "source_generation": generation, "project": "mega2"},
            )
    return mg.write_bundle_archive(path, envelope)


class D95DrillLedgerTests(unittest.TestCase):
    """DL-95: ledger registration, flock keep-alive, cleanup and the opened drill CLI."""

    def test_dl95_ledger_is_planned_before_any_asset_with_0600_and_parent_fsync(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runs = root / "drill-runs"
            synced = []
            path = mg.plan_drill_run(runs, run_id="drill-0001", policy="destroy",
                                     dir_sync=lambda directory: synced.append(Path(directory)))
            self.assertEqual(path, runs / "drill-0001.json")
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            self.assertEqual(synced, [runs])
            document = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(document["status"], "planned")
            self.assertEqual(document["owner_pid"], os.getpid())
            self.assertEqual(document["assets"], [])
            self.assertEqual(mg.drill_runs_dir({"paths": {"drill_runs_dir": str(runs)}}), runs)
            with self.assertRaises(mg.MigrateError):
                mg.drill_runs_dir({"paths": {}})
            with self.assertRaises(mg.MigrateError):
                mg.plan_drill_run(runs, run_id="drill-0002", policy="keep")

    def test_dl95_ledger_flock_keeps_a_concurrent_session_alive(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp) / "drill-runs"
            started = mg.start_drill_run(runs, run_id="drill-0003", policy="retain")
            try:
                self.assertEqual(mg.read_drill_run(runs / "drill-0003.json")["status"], "active")
                self.assertTrue(mg.drill_lock_is_held(mg.drill_run_lock_path(runs, "drill-0003")))
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.start_drill_run(runs, run_id="drill-0003", policy="retain")
                self.assertEqual(caught.exception.code, "DRILL_RUN_LOCKED")
            finally:
                mg.release_drill_run_lock(started["lock"])
            self.assertFalse(mg.drill_lock_is_held(mg.drill_run_lock_path(runs, "drill-0003")))

    def test_dl95_drill_cleanup_clears_stale_ledgers_idempotently(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runs = root / "drill-runs"
            asset = root / "asset-0004"
            asset.mkdir()
            (asset / "plaintext.txt").write_text("payload", encoding="utf-8")
            mg.plan_drill_run(runs, run_id="drill-0004", policy="retain", owner_pid=4242, boot="boot-a")
            mg.record_drill_asset(runs, "drill-0004", asset)
            report = mg.drill_cleanup(runs, boot="boot-a", pid_probe=self.missing_pid)
            self.assertEqual(report["cleaned"], ["drill-0004"])
            self.assertFalse(asset.exists())
            self.assertFalse((runs / "drill-0004.json").exists())
            again = mg.drill_cleanup(runs, boot="boot-a", pid_probe=self.missing_pid)
            self.assertEqual(again["cleaned"], [])
            self.assertEqual(again["scanned"], 0)

    def missing_pid(self, pid, signal):
        raise ProcessLookupError(pid)

    def test_dl95_drill_cleanup_leaves_an_active_flock_session_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runs = root / "drill-runs"
            asset = root / "asset-0005"
            asset.mkdir()
            started = mg.start_drill_run(runs, run_id="drill-0005", policy="retain", owner_pid=4242,
                                         boot="boot-a")
            try:
                mg.record_drill_asset(runs, "drill-0005", asset)
                report = mg.drill_cleanup(runs, boot="boot-a", pid_probe=self.missing_pid)
                self.assertEqual(report["kept_active"], ["drill-0005"])
                self.assertEqual(report["cleaned"], [])
                self.assertTrue(asset.exists())
                self.assertTrue((runs / "drill-0005.json").exists())
            finally:
                mg.release_drill_run_lock(started["lock"])
            after = mg.drill_cleanup(runs, boot="boot-a", pid_probe=self.missing_pid)
            self.assertEqual(after["cleaned"], ["drill-0005"])
            self.assertFalse(asset.exists())

    def test_dl95_boot_id_mismatch_makes_a_ledger_stale(self):
        document = {"owner_pid": os.getpid(), "boot_id": "boot-a", "status": "active"}
        self.assertTrue(mg.drill_run_alive(document, boot="boot-a"))
        self.assertFalse(mg.drill_run_alive(document, boot="boot-b"))
        self.assertFalse(mg.drill_run_alive({"owner_pid": 0, "boot_id": "boot-a"}, boot="boot-a"))

    def test_dl95_drill_policy_retain_keeps_assets_and_destroy_removes_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = drill_archive(root / "drill.tar", {"payload/var/lib/mega2/data.txt": "payload"})
            runs = root / "drill-runs"
            pg = mock.Mock()
            pg.query.return_value = [(1, "pending", None, 0, None, 0)]
            base = {"archive": str(archive), "passphrase": PASSPHRASE, "work_root": str(root / "work"),
                    "runs_root": str(runs), "kdf_iters": KDF_ITERS, "expected_generation": 3,
                    "pg": pg}
            retained = mg.run_drill_import_with_ledger({"archive": str(archive), "drill_policy": "retain"},
                                                       drivers=dict(base, run_id="drill-0006"))
            self.assertTrue(retained["ledger"]["retained"])
            sentinel_reads = [c for c in pg.query.call_args_list if c.args and c.args[0] == mg.OUTBOX_SENTINEL_SQL]
            self.assertGreaterEqual(len(sentinel_reads), 3)
            self.assertTrue(Path(retained["workspace"]).is_dir())
            self.assertTrue((runs / "drill-0006.json").is_file())
            destroyed = mg.run_drill_import_with_ledger({"archive": str(archive), "drill_policy": "destroy"},
                                                        drivers=dict(base, run_id="drill-0007"))
            self.assertFalse(destroyed["ledger"]["retained"])
            self.assertFalse(Path(destroyed["workspace"]).exists())
            self.assertFalse((runs / "drill-0007.json").exists())

    def test_dl95_opened_drill_cli_reports_drill_archive_required_for_a_missing_path(self):
        self.assertTrue(mg.migrate_gate_state()["migrate import drill"])
        self.assertTrue(mg.migrate_gate_state()["migrate drill-cleanup"])
        out, err = io.StringIO(), io.StringIO()
        code = mg.migrate_cli(["import", "--intent=drill", "/nonexistent"], out=out, err=err)
        self.assertEqual(code, 2)
        text = err.getvalue()
        self.assertIn("DRILL_ARCHIVE_REQUIRED", text)
        self.assertNotIn("MIGRATE_DRILL_NOT_YET_ENABLED", text)
        with tempfile.TemporaryDirectory() as tmp:
            out, err = io.StringIO(), io.StringIO()
            code = mg.migrate_cli(["drill-cleanup", "--run-id", "drill-0008"], out=out, err=err,
                                  drivers={"runs_root": tmp, "pid_probe": self.missing_pid})
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out.getvalue())["scanned"], 0)

    def test_dl95_missing_archive_does_not_create_a_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp) / "drill-runs"
            out, err = io.StringIO(), io.StringIO()
            code = mg.migrate_cli(["import", "--intent=drill", "/nonexistent"], out=out, err=err,
                                  drivers={"runs_root": str(runs), "passphrase": PASSPHRASE})
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "DRILL_ARCHIVE_REQUIRED")
            self.assertFalse(runs.exists())

    def test_dl95_destroy_removes_the_restore_root_with_the_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = drill_archive(root / "drill.tar", {"payload/var/lib/mega2/data.txt": "payload"})
            runs = root / "drill-runs"
            result = mg.run_drill_import_with_ledger(
                {"archive": str(archive), "drill_policy": "destroy"},
                drivers={"passphrase": PASSPHRASE, "work_root": str(root / "work"),
                         "runs_root": str(runs), "run_id": "drill-0009", "expected_generation": 3,
                         "pg": mock.Mock(**{"query.return_value": [(1, "pending", None, 0, None, 0)]})},
            )
            self.assertFalse(result["ledger"]["retained"])
            self.assertFalse(Path(result["workspace"]).exists())
            self.assertFalse(Path(result["restore_root"]).exists())
            self.assertFalse((runs / "drill-0009.json").exists())

    def test_dl95_asset_remove_surfaces_permission_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            asset = Path(tmp) / "asset-perm"
            asset.mkdir()
            (asset / "plaintext.txt").write_text("payload", encoding="utf-8")
            with mock.patch.object(mg.shutil, "rmtree", side_effect=PermissionError("denied")):
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.remove_drill_asset(asset)
            self.assertEqual(caught.exception.code, "DRILL_ASSET_REMOVE_FAILED")
            self.assertTrue(asset.exists())

    def test_dl95_unsafe_run_id_is_refused_before_any_ledger_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp) / "drill-runs"
            with self.assertRaises(mg.MigrateError) as caught:
                mg.plan_drill_run(runs, run_id="../escape", policy="destroy")
            self.assertEqual(caught.exception.code, "DRILL_RUN_ID_INVALID")
            self.assertFalse(runs.exists())

    def test_dl95_interruption_uses_the_preregistered_asset_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runs = root / "drill-runs"
            drivers = {
                "work_root": str(root / "work"), "runs_root": str(runs), "run_id": "crash-1",
                "expected_generation": 3, "passphrase": PASSPHRASE,
            }
            with mock.patch.object(mg, "run_drill_import", side_effect=KeyboardInterrupt("stop")):
                with self.assertRaises(KeyboardInterrupt):
                    mg.run_drill_import_with_ledger({}, drivers=drivers)
            self.assertFalse((runs / "crash-1.json").exists())
            self.assertFalse((root / "work" / "mega2-drill-workspace-crash-1").exists())

    def test_dl95_cli_boot_id_defaults_to_the_current_boot(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp) / "drill-runs"
            document = {
                "schema": mg.DRILL_RUN_SCHEMA, "run_id": "boot-old", "status": "active",
                "policy": "retain", "owner_pid": os.getpid(), "boot_id": "OLD-BOOT", "assets": [],
            }
            mg.write_drill_run(runs / "boot-old.json", document)
            report = mg.drill_cleanup(runs)
            self.assertEqual(report["cleaned"], ["boot-old"])
            self.assertFalse((runs / "boot-old.json").exists())

    def test_dl95_cli_valid_drill_uses_a_passphrase_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = drill_archive(root / "drill.tar", {"payload/var/lib/mega2/data.txt": "payload"})
            secret = root / "pass.txt"
            secret.write_bytes(PASSPHRASE + b"\n")
            os.chmod(secret, 0o600)
            pg = mock.Mock()
            pg.query.return_value = [(1, "pending", None, 0, None, 0)]
            out, err = io.StringIO(), io.StringIO()
            code = mg.migrate_cli([
                "import", "--intent=drill", str(archive), "--passphrase-file", str(secret),
                "--drill-policy", "retain",
            ], out=out, err=err, drivers={
                "work_root": str(root / "work"), "runs_root": str(root / "runs"), "run_id": "cli-drill",
                "expected_generation": 3, "pg": pg,
            })
            self.assertEqual(code, 0, err.getvalue())
            self.assertTrue(json.loads(out.getvalue())["ok"])
            sentinel_reads = [c for c in pg.query.call_args_list if c.args and c.args[0] == mg.OUTBOX_SENTINEL_SQL]
            self.assertGreaterEqual(len(sentinel_reads), 3)
            self.assertTrue((root / "runs" / "cli-drill.json").is_file())
