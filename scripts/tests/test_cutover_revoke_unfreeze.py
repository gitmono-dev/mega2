"""Wave 5D Part 2: DL-52 revoke-receipt advance and cold fencing restore."""
import fcntl
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_SCRIPTS = Path(__file__).resolve().parents[1]
_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_SCRIPTS))
from deploy_local.py import manifest as mf
from deploy_local.py import migrator as mg
from deploy_local.py import updater as upd

SCRIPT = _ROOT / "deploy-local.sh"
PLAN_COMMIT = hashlib.sha256(b"revoke:target-001challenge-abcs3cret-revoke").hexdigest()


def pg_lock_state():
    return {
        "apply_order": ["mega2"],
        "lock_phase": "locked",
        "maintenance_db": "postgres",
        "databases": {
            "mega2": {"orig_managed_db_acl": None, "orig_managed_db_settings": []},
        },
    }


def freeze_services():
    return {"mega2": mg.absent_service_tuple("mega2")}


def revoke_secret_fixture():
    return {
        "target_id": "target-001",
        "target_challenge": "challenge-abc",
        "revoke_secret": "s3cret-revoke",
    }


def revoke_receipt(**overrides):
    secret = revoke_secret_fixture()
    receipt = dict(secret)
    receipt["revoke_commit"] = PLAN_COMMIT
    receipt.update(overrides)
    return receipt


def write_freeze_state(root, fstab_path, *, freeze_seq=2, project="mega2"):
    owned = [{
        "source": "/dev/disk2",
        "mount_point": "/Volumes/mega2",
        "fs_type": "apfs",
        "options": "ro",
    }]
    manifest = {
        "external_pg": {"lock_state": pg_lock_state()},
        "mount_groups": {"data": {"mount": "/srv/mega2"}},
        "binds": [],
        "ports": {},
    }
    document = mg.build_pre_freeze_state(
        tx_id="freeze-tx-1",
        project=project,
        freeze_seq=freeze_seq,
        services=freeze_services(),
        freeze_manifest=manifest,
        lvm={"lv_path": "/dev/vg0/data", "lv_uuid": "uuid-1"},
        fstab={"path": str(fstab_path), "owned_entries": owned, "created_by_mega2": False},
    )
    mg.write_pre_freeze_state(root, document)
    return document


def migrated_out_manifest(root, **overrides):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    receipt = revoke_receipt()
    document = mf.new_manifest(
        "dep-0001", "mega2", str(root), generation=4, challenge_state="migrated-out",
    )
    document["freeze_seq"] = 2
    document["active_grant"] = {
        "source_deployment_id": "dep-0001",
        "source_generation": 3,
        "grant_tx_id": "grant-tx-1",
        "target_id": receipt["target_id"],
        "target_challenge": receipt["target_challenge"],
        "revoke_commit": receipt["revoke_commit"],
        "freeze_seq": 2,
        "final_snapshot_sha256": hashlib.sha256(b"snapshot").hexdigest(),
        "issued_at_utc": "2026-12-17T00:00:00Z",
        "expires_at_utc": "2026-12-17T01:00:00Z",
    }
    document.update(overrides)
    path = mf.manifest_path(root)
    mf.sync_manifest_durable(path, document)
    return path


class LvmHost:
    def __init__(self, *, uuid="uuid-1", writable=False, mismatch=False):
        self.uuid = uuid
        self.writable = writable
        self.mismatch = mismatch
        self.calls = []

    def run(self, argv):
        argv = [str(part) for part in argv]
        self.calls.append(argv)
        joined = " ".join(argv)
        if "lv_uuid,lv_attr" in joined:
            attr = "-wi-ao----" if self.writable else "-ri---p-"
            return 0, "%s %s\n" % (self.uuid, attr), ""
        if argv and argv[0] == "lvchange":
            self.writable = True
            return 0, "", ""
        if argv and argv[0] == "lvs":
            return 0, "%s\n" % ("-wi-ao----" if self.writable else "-ri---p-"), ""
        if argv and argv[0] == "blockdev":
            if self.mismatch:
                return 0, "1\n", ""
            return 0, "%s\n" % ("0" if self.writable else "1"), ""
        return 0, "", ""


class D52RevokeAdvanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        os.chmod(self.root, 0o700)
        self.authority = self.root / "authority"
        self.fstab = self.root / "fstab"
        self.fstab.write_text(
            "/dev/disk1 /Volumes/Ext hfs rw 0 0\n/dev/disk2 /Volumes/mega2 apfs ro 0 0\n",
            encoding="utf-8",
        )
        self.manifest = migrated_out_manifest(self.authority)
        write_freeze_state(self.authority, self.fstab)
        self.lock_env = {
            "HOME": str(self.root / "home"),
            "MEGA2_DEPLOY_DIR": str(self.root / "deploy"),
            "XDG_CONFIG_HOME": str(self.root / "xdg"),
        }
        self.host_lock = self.root / "mega2-fstab.lock"

    def tearDown(self):
        self.tmp.cleanup()

    def advance(self, receipt=None, **overrides):
        arguments = {
            "manifest_path": self.manifest,
            "authority_root": self.authority,
            "receipt": receipt or revoke_receipt(),
            "tx_id": "revoke-tx-1",
            "env": self.lock_env,
            "home": self.lock_env["HOME"],
        }
        arguments.update(overrides)
        return mg.advance_revoke_unfreezing(**arguments)

    def test_dl52_revoke_commit_matches_plan_concatenation(self):
        secret = revoke_secret_fixture()
        derived = mg.derive_revoke_commit(
            secret["target_id"], secret["target_challenge"], secret["revoke_secret"],
        )
        self.assertEqual(derived, PLAN_COMMIT)
        self.assertNotEqual(
            derived,
            hashlib.sha256(b"revoke:target-001:challenge-abc:s3cret-revoke").hexdigest(),
        )
        document = mf.load_manifest(self.manifest)
        verified = mg.verify_revoke_receipt(revoke_receipt(), document)
        self.assertEqual(verified["revoke_commit"], PLAN_COMMIT)

    def test_dl52_revoke_receipt_must_match_active_grant(self):
        document = mf.load_manifest(self.manifest)
        receipt = revoke_receipt()
        wrong_secret = dict(receipt)
        wrong_secret["revoke_secret"] = "other-secret"
        wrong_secret["revoke_commit"] = mg.derive_revoke_commit(
            wrong_secret["target_id"], wrong_secret["target_challenge"], wrong_secret["revoke_secret"],
        )
        before = self.manifest.read_bytes()
        with self.assertRaises(mg.MigrateError) as caught:
            self.advance(receipt=wrong_secret)
        self.assertEqual(caught.exception.code, "REVOKE_RECEIPT_MISMATCH")
        self.assertEqual(self.manifest.read_bytes(), before)
        other_target = revoke_receipt(target_id="target-999")
        other_target["revoke_commit"] = mg.derive_revoke_commit(
            other_target["target_id"], other_target["target_challenge"], other_target["revoke_secret"],
        )
        with self.assertRaises(mg.MigrateError) as caught_target:
            mg.verify_revoke_receipt(other_target, document)
        self.assertEqual(caught_target.exception.code, "REVOKE_RECEIPT_MISMATCH")
        stripped = dict(receipt)
        del stripped["revoke_secret"]
        with self.assertRaises(mg.MigrateError) as caught_invalid:
            mg.verify_revoke_receipt(stripped, document)
        self.assertEqual(caught_invalid.exception.code, "REVOKE_RECEIPT_INVALID")
        grant_mismatch = dict(document)
        grant_mismatch["active_grant"] = dict(document["active_grant"])
        grant_mismatch["active_grant"]["revoke_commit"] = "0" * 64
        with self.assertRaises(mg.MigrateError) as caught_grant:
            mg.verify_revoke_receipt(receipt, grant_mismatch)
        self.assertEqual(caught_grant.exception.code, "REVOKE_RECEIPT_MISMATCH")
        on_disk = json.loads(self.manifest.read_text(encoding="utf-8"))
        on_disk["active_grant"]["revoke_commit"] = "0" * 64
        mf.sync_manifest_durable(self.manifest, on_disk)
        before_grant = self.manifest.read_bytes()
        unbound = revoke_receipt()
        del unbound["revoke_commit"]
        with self.assertRaises(mg.MigrateError) as caught_advance:
            self.advance(receipt=unbound)
        self.assertEqual(caught_advance.exception.code, "REVOKE_RECEIPT_MISMATCH")
        self.assertEqual(self.manifest.read_bytes(), before_grant)

    def test_dl52_advance_persists_revoke_unfreezing_and_bumps_generation_once(self):
        receipt = revoke_receipt()
        first = self.advance(receipt=receipt)
        self.assertEqual(first["challenge_state"], "revoke_unfreezing")
        self.assertEqual(first["consumed_revoke_commit"], PLAN_COMMIT)
        self.assertEqual(first["generation"], 5)
        self.assertTrue(first["bumped"])
        on_disk = mf.load_manifest(self.manifest)
        self.assertEqual(on_disk["challenge_state"], "revoke_unfreezing")
        self.assertEqual(on_disk["consumed_revoke_commit"], PLAN_COMMIT)
        self.assertEqual(on_disk["generation"], 5)
        second = self.advance(receipt=receipt)
        self.assertEqual(second["generation"], 5)
        self.assertFalse(second["bumped"])
        self.assertEqual(mf.load_manifest(self.manifest)["generation"], 5)

    def test_dl52_pending_marker_before_replace_still_advances(self):
        marker = mf.pending_sync_path(self.manifest)
        marker.write_text("pending\n", encoding="utf-8")
        os.chmod(marker, 0o600)
        result = self.advance()
        self.assertEqual(result["challenge_state"], "revoke_unfreezing")
        self.assertEqual(result["generation"], 5)
        on_disk = mf.load_manifest(self.manifest)
        self.assertEqual(on_disk["challenge_state"], "revoke_unfreezing")
        self.assertEqual(on_disk["consumed_revoke_commit"], PLAN_COMMIT)
        self.assertFalse(mf.pending_sync(self.manifest))

    def test_dl52_fsync_failure_restart_converges_without_second_bump(self):
        receipt = revoke_receipt()
        syncs = []

        def failing_dir_sync(_directory):
            syncs.append(_directory)
            raise OSError("simulated directory fsync failure")

        with self.assertRaises(mg.MigrateError) as caught:
            self.advance(receipt=receipt, dir_sync=failing_dir_sync)
        self.assertEqual(caught.exception.code, "MANIFEST_DIR_SYNC_PENDING")
        self.assertTrue(mf.pending_sync(self.manifest))
        on_disk = mf.load_manifest(self.manifest)
        self.assertEqual(on_disk["generation"], 5)
        self.assertEqual(on_disk["challenge_state"], "revoke_unfreezing")
        held = upd.acquire_dual_lock("mega2", authority_root=self.authority)
        try:
            with self.assertRaises(mg.MigrateError) as busy:
                mg.resume_pending_revoke_unfreezing(
                    self.manifest, receipt, tx_id="revoke-tx-1",
                    env=self.lock_env, home=self.lock_env["HOME"],
                )
            self.assertEqual(busy.exception.code, "AUTHORITY_LOCK_BUSY")
        finally:
            upd.release_dual_lock(held)
        resumed_syncs = []

        def counting_sync(directory):
            resumed_syncs.append(str(directory))
            return mf.fsync_dir(directory)

        resumed = mg.resume_pending_revoke_unfreezing(
            self.manifest, receipt, tx_id="revoke-tx-1",
            env=self.lock_env, home=self.lock_env["HOME"], dir_sync=counting_sync,
        )
        self.assertTrue(resumed["rolled_forward"])
        self.assertEqual(resumed["generation"], 5)
        self.assertEqual(resumed["consumed_revoke_commit"], PLAN_COMMIT)
        self.assertTrue(resumed_syncs)
        self.assertFalse(mf.pending_sync(self.manifest))
        self.assertEqual(mf.load_manifest(self.manifest)["generation"], 5)

        def failing_again(_directory):
            raise OSError("directory fsync still failing")

        marker = mf.pending_sync_path(self.manifest)
        marker.write_text("pending\n", encoding="utf-8")
        with self.assertRaises(mg.MigrateError) as again:
            mg.resume_pending_revoke_unfreezing(
                self.manifest, receipt, env=self.lock_env, home=self.lock_env["HOME"],
                dir_sync=failing_again,
            )
        self.assertEqual(again.exception.code, "MANIFEST_DIR_SYNC_PENDING")
        self.assertIsInstance(again.exception, mg.MigrateError)

    def test_dl52_lvm_restore_verifies_three_readings(self):
        host = LvmHost(uuid="uuid-1", writable=False)
        document = {"lvm": {"lv_path": "/dev/vg0/data", "lv_uuid": "uuid-1"}}
        result = mg.restore_lvm_after_revoke(document, host=host)
        self.assertTrue(result["lvm"]["writable"])
        self.assertEqual(result["lvm"]["getro"], 0)
        self.assertEqual(result["lvm"]["lv_attr"], "-wi-ao----")
        self.assertTrue(all(result["readings"].values()))
        self.assertTrue(any(call[0] == "lvchange" for call in host.calls))
        with self.assertRaises(mg.MigrateError) as caught:
            mg.lvm_readings_consistent(
                {"lv_uuid": "uuid-1"},
                {"lv_uuid": "uuid-1", "lv_attr": "-ri---p-", "getro": 1, "writable": False},
            )
        self.assertEqual(caught.exception.code, "STORAGE_FENCE_UNPROVABLE")
        mismatched = LvmHost(uuid="uuid-1", writable=False, mismatch=True)
        with self.assertRaises(mg.MigrateError) as host_caught:
            mg.restore_lvm_after_revoke(document, host=mismatched)
        self.assertEqual(host_caught.exception.code, "STORAGE_FENCE_UNPROVABLE")

    def test_dl52_fstab_restore_under_host_lock_and_unconditional_fsync(self):
        document = {
            "fstab": {
                "path": str(self.fstab),
                "owned_entries": [{
                    "source": "/dev/disk2",
                    "mount_point": "/Volumes/mega2",
                    "fs_type": "apfs",
                    "options": "ro",
                }],
                "created_by_mega2": False,
            }
        }
        observed = []
        real_fsync = mf.fsync_dir

        def watching_fsync(directory):
            fd = os.open(str(self.host_lock), os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                observed.append("free")
            except OSError:
                observed.append("busy")
            finally:
                os.close(fd)
            return real_fsync(directory)

        result = mg.restore_fstab_after_revoke(
            document, host=LvmHost(), host_lock_path=str(self.host_lock), fsync_dir=watching_fsync,
        )
        self.assertTrue(result["fsynced"])
        self.assertEqual(observed, ["busy"])
        self.assertEqual(
            self.fstab.read_text(encoding="utf-8"),
            "/dev/disk1 /Volumes/Ext hfs rw 0 0\n",
        )
        self.assertEqual(stat.S_IMODE(os.stat(self.host_lock).st_mode), 0o600)

        def failing_fsync(_directory):
            raise OSError("directory fsync failed")

        self.fstab.write_text(
            "/dev/disk1 /Volumes/Ext hfs rw 0 0\n/dev/disk2 /Volumes/mega2 apfs ro 0 0\n",
            encoding="utf-8",
        )
        with self.assertRaises(mg.MigrateError) as caught:
            mg.restore_fstab_after_revoke(
                document, host=LvmHost(), host_lock_path=str(self.host_lock), fsync_dir=failing_fsync,
            )
        self.assertEqual(caught.exception.code, "STORAGE_FENCE_UNPROVABLE")

    def test_dl52_coordinator_restores_lvm_and_fstab_from_freeze_state(self):
        held = upd.acquire_dual_lock("mega2", authority_root=self.authority)
        before = self.manifest.read_bytes()
        try:
            with self.assertRaises(mg.MigrateError) as busy:
                mg.revoke_cold_fencing_restore(
                    self.manifest, self.authority, revoke_receipt(), tx_id="revoke-tx-1",
                    host=LvmHost(), host_lock_path=str(self.host_lock),
                    env=self.lock_env, home=self.lock_env["HOME"],
                )
            self.assertEqual(busy.exception.code, "AUTHORITY_LOCK_BUSY")
            self.assertEqual(self.manifest.read_bytes(), before)
        finally:
            upd.release_dual_lock(held)
        host = LvmHost(uuid="uuid-1", writable=False)
        result = mg.revoke_cold_fencing_restore(
            self.manifest, self.authority, revoke_receipt(), tx_id="revoke-tx-1",
            host=host, host_lock_path=str(self.host_lock),
            env=self.lock_env, home=self.lock_env["HOME"],
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["challenge_state"], "revoke_unfreezing")
        self.assertEqual(result["generation"], 5)
        self.assertTrue(any(call[0] == "lvchange" for call in host.calls))
        self.assertTrue(result["lvm"]["lvm"]["writable"])
        self.assertTrue(result["fstab"]["fsynced"])
        self.assertEqual(
            self.fstab.read_text(encoding="utf-8"),
            "/dev/disk1 /Volumes/Ext hfs rw 0 0\n",
        )
        self.assertTrue(self.host_lock.exists())

    def test_dl52_missing_freeze_state_refuses_before_storage_restore(self):
        (self.authority / mg.FREEZE_STATE_NAME).unlink()
        host = LvmHost()
        before = self.manifest.read_bytes()
        with self.assertRaises(mg.MigrateError) as caught:
            mg.revoke_cold_fencing_restore(
                self.manifest, self.authority, revoke_receipt(), tx_id="revoke-tx-1",
                host=host, host_lock_path=str(self.host_lock),
                env=self.lock_env, home=self.lock_env["HOME"],
            )
        self.assertEqual(caught.exception.code, "FREEZE_STATE_MISSING")
        self.assertEqual(self.manifest.read_bytes(), before)
        self.assertEqual(host.calls, [])

    def test_dl52_partial_freeze_records_never_restore(self):
        for section, field in (("lvm", "lv_path"), ("fstab", "path"), ("fstab", "owned_entries")):
            state = mg.read_pre_freeze_state(self.authority)
            del state[section][field]
            mg.write_pre_freeze_state(self.authority, state)
            before = self.manifest.read_bytes()
            host = LvmHost()
            with self.assertRaises(mg.MigrateError) as caught:
                mg.revoke_cold_fencing_restore(
                    self.manifest, self.authority, revoke_receipt(), tx_id="revoke-tx-1",
                    host=host, host_lock_path=str(self.host_lock),
                    env=self.lock_env, home=self.lock_env["HOME"],
                )
            self.assertEqual(caught.exception.code, "FREEZE_STATE_SCHEMA")
            self.assertEqual(self.manifest.read_bytes(), before)
            self.assertEqual(host.calls, [])
            write_freeze_state(self.authority, self.fstab)

    def test_dl52_darwin_table_lock_blocks_restore_without_changes(self):
        handle = mg.acquire_darwin_fstab_lock(str(self.fstab))
        before = self.fstab.read_bytes()
        try:
            document = {"fstab": {"path": str(self.fstab), "owned_entries": [], "created_by_mega2": False}}
            with self.assertRaises(mg.MigrateError) as caught:
                mg.restore_fstab_after_revoke(document, host=LvmHost(), host_lock_path=str(self.host_lock))
            self.assertEqual(caught.exception.code, "FSTAB_LOCK_BUSY")
            self.assertEqual(self.fstab.read_bytes(), before)
        finally:
            mg.release_darwin_fstab_lock(handle)

    def test_dl52_project_change_under_lock_fails_before_sync(self):
        original = mf.load_manifest(self.manifest)
        changed = dict(original, project="other")
        with mock.patch.object(mf, "load_manifest", side_effect=[original, changed, changed]):
            with self.assertRaises(mg.MigrateError) as caught:
                self.advance()
        self.assertEqual(caught.exception.code, "AUTHORITY_CONFLICT")
        self.assertEqual(mf.current_generation(original), 4)

    def test_dl52_empty_receipt_commit_is_not_implied(self):
        before = self.manifest.read_bytes()
        with self.assertRaises(mg.MigrateError) as caught:
            self.advance(receipt=revoke_receipt(revoke_commit=""))
        self.assertEqual(caught.exception.code, "REVOKE_RECEIPT_MISMATCH")
        self.assertEqual(self.manifest.read_bytes(), before)
        with self.assertRaises(mg.MigrateError) as boundary:
            self.advance(receipt=revoke_receipt(target_id="target-00", target_challenge="1challenge-abc"))
        self.assertEqual(boundary.exception.code, "REVOKE_RECEIPT_MISMATCH")

    def test_dl52_bad_receipt_and_sync_failure_do_not_restore_early(self):
        host = LvmHost()
        before = self.fstab.read_bytes()
        with self.assertRaises(mg.MigrateError):
            mg.revoke_cold_fencing_restore(
                self.manifest, self.authority, revoke_receipt(revoke_secret="wrong"), tx_id="revoke-tx-1",
                host=host, host_lock_path=str(self.host_lock),
                env=self.lock_env, home=self.lock_env["HOME"],
            )
        self.assertEqual(host.calls, [])
        self.assertEqual(self.fstab.read_bytes(), before)

        def failing_sync(_directory):
            raise OSError("sync pending")

        with self.assertRaises(mg.MigrateError):
            mg.revoke_cold_fencing_restore(
                self.manifest, self.authority, revoke_receipt(), tx_id="revoke-tx-1",
                host=host, host_lock_path=str(self.host_lock), dir_sync=failing_sync,
                env=self.lock_env, home=self.lock_env["HOME"],
            )
        self.assertEqual(host.calls, [])
        self.assertEqual(self.fstab.read_bytes(), before)
        result = mg.revoke_cold_fencing_restore(
            self.manifest, self.authority, revoke_receipt(), tx_id="revoke-tx-1",
            host=host, host_lock_path=str(self.host_lock),
            env=self.lock_env, home=self.lock_env["HOME"],
        )
        self.assertEqual(result["generation"], 5)

    def test_dl52_noop_restore_still_fsyncs_and_wraps_failure(self):
        document = {"fstab": {"path": str(self.fstab), "owned_entries": [], "created_by_mega2": False}}
        calls = []
        result = mg.restore_fstab_after_revoke(
            document, host=LvmHost(), host_lock_path=str(self.host_lock),
            fsync_dir=lambda directory: calls.append(str(directory)),
        )
        self.assertTrue(result["fsynced"])
        self.assertTrue(calls)

        def failing(_directory):
            raise OSError("sync failed")

        with self.assertRaises(mg.MigrateError) as caught:
            mg.restore_fstab_after_revoke(
                document, host=LvmHost(), host_lock_path=str(self.host_lock), fsync_dir=failing,
            )
        self.assertEqual(caught.exception.code, "STORAGE_FENCE_UNPROVABLE")

    def test_dl52_revoke_receipt_cli_stays_closed(self):
        out = io.StringIO()
        err = io.StringIO()
        code = mg.migrate_cli(["unfreeze", "--revoke-receipt", "/nonexistent"], out=out, err=err)
        self.assertEqual(code, 2)
        self.assertIn("MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED", err.getvalue())
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.root / "cli-home"),
            "TMPDIR": str(self.root / "cli-tmp"),
            "MEGA2_DEPLOY_DIR": str(self.root / "cli-deploy"),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        Path(env["HOME"]).mkdir()
        Path(env["TMPDIR"]).mkdir()
        ran = subprocess.run(
            [str(SCRIPT), "--non-interactive", "migrate", "unfreeze", "--revoke-receipt", "/nonexistent"],
            env=env, capture_output=True, text=True,
        )
        self.assertNotEqual(ran.returncode, 0)
        self.assertIn("MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED", ran.stdout + ran.stderr)


if __name__ == "__main__":
    unittest.main()
