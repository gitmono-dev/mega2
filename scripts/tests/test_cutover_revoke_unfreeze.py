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
        if argv[:2] == ["systemctl", "daemon-reload"]:
            return 0, "", ""
        if argv[:2] == ["systemctl", "show"]:
            return 0, "DropInPaths=\n", ""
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


class DropinHost(LvmHost):
    def __init__(self, dropin_path, *, show_rc=0, show_paths="", host_lock=None, show_output=None, **kwargs):
        super().__init__(**kwargs)
        self.dropin_path = str(dropin_path)
        self.show_rc = show_rc
        self.show_paths = show_paths
        self.show_output = show_output
        self.host_lock = None if host_lock is None else str(host_lock)
        self.show_calls = 0
        self.reload_calls = 0
        self.lock_observations = []

    def observe_lock(self, action):
        if not self.host_lock:
            return
        fd = os.open(self.host_lock, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.lock_observations.append((action, "free"))
        except OSError:
            self.lock_observations.append((action, "busy"))
        finally:
            os.close(fd)

    def run(self, argv):
        argv = [str(part) for part in argv]
        if argv[:2] == ["systemctl", "daemon-reload"]:
            self.observe_lock("daemon-reload")
            self.reload_calls += 1
            self.calls.append(argv)
            return 0, "", ""
        if argv[:2] == ["systemctl", "show"]:
            self.observe_lock("show")
            self.show_calls += 1
            self.calls.append(argv)
            if self.show_rc != 0:
                return self.show_rc, "", "unit unavailable"
            if self.show_output is not None:
                return 0, self.show_output, ""
            return 0, "DropInPaths=" + self.show_paths + "\n", ""
        return super().run(argv)


class D147DropinRevokeTests(D52RevokeAdvanceTests):
    def setUp(self):
        super().setUp()
        self.systemd_dir = self.root / "etc-systemd-system"
        self.dropin_dir = self.systemd_dir / "srv-data.mount.d"
        self.dropin_dir.mkdir(parents=True)
        self.dropin = self.dropin_dir / "99-mega2-freeze.conf"
        self.dropin.write_text("[Mount]\nOptions=ro\n", encoding="utf-8")
        document = read_freeze_document(self.authority)
        document["systemd"] = {
            "unit_name": "srv-data.mount",
            "dropin_path": str(self.dropin),
            "dropin_dir": str(self.dropin_dir),
            "dropin_dir_created_by_mega2": True,
            "dropin_written_by_mega2": True,
            "frozen_unit_sha256": mg.file_digest(self.dropin),
            "systemd_dir": str(self.systemd_dir),
        }
        mg.write_pre_freeze_state(self.authority, document)

    def restore(self, host, **overrides):
        arguments = {
            "manifest_path": self.manifest,
            "authority_root": self.authority,
            "receipt": revoke_receipt(),
            "tx_id": "revoke-tx-1",
            "host": host,
            "host_lock_path": str(self.host_lock),
            "env": self.lock_env,
            "home": self.lock_env["HOME"],
        }
        arguments.update(overrides)
        return mg.revoke_cold_fencing_restore(**arguments)

    def test_dl147_dropin_removed_under_host_lock_after_revoke(self):
        host = DropinHost(self.dropin, uuid="uuid-1", writable=False, host_lock=self.host_lock)
        observed = []
        real_fsync = mf.fsync_dir

        def watching_fsync(directory):
            fd = os.open(str(self.host_lock), os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                observed.append("free")
            except OSError:
                observed.append("busy")
            finally:
                os.close(fd)
            return real_fsync(directory)

        result = self.restore(host, fsync_dir=watching_fsync)
        self.assertTrue(result["ok"])
        self.assertEqual(result["generation"], 5)
        self.assertEqual(result["dropin"]["phase"], "reloaded")
        self.assertTrue(result["dropin"]["removed"])
        self.assertFalse(self.dropin.exists())
        self.assertFalse(self.dropin_dir.exists())
        self.assertEqual(host.show_calls, 1)
        self.assertEqual(host.reload_calls, 1)
        self.assertEqual(host.lock_observations, [("daemon-reload", "busy"), ("show", "busy")])
        self.assertTrue(observed)
        self.assertTrue(all(item == "busy" for item in observed))
        self.assertEqual(mf.load_manifest(self.manifest)["challenge_state"], "revoke_unfreezing")
        self.assertEqual(read_freeze_document(self.authority)["systemd"]["dropin_unfreeze_phase"], "reloaded")

    def test_dl147_pending_sync_retry_converges_and_removes_dropin(self):
        def failing_sync(_directory):
            raise OSError("simulated directory fsync failure")

        host = DropinHost(self.dropin, uuid="uuid-1", writable=False)
        with self.assertRaises(mg.MigrateError) as caught:
            self.restore(host, dir_sync=failing_sync)
        self.assertEqual(caught.exception.code, "MANIFEST_DIR_SYNC_PENDING")
        self.assertTrue(mf.pending_sync(self.manifest))
        retry = self.restore(host)
        self.assertEqual(retry["generation"], 5)
        self.assertFalse(self.dropin.exists())
        self.assertEqual(retry["dropin"]["phase"], "reloaded")
        self.assertEqual(mf.load_manifest(self.manifest)["generation"], 5)
        again = self.restore(DropinHost(self.dropin, uuid="uuid-1", writable=True))
        self.assertEqual(again["generation"], 5)
        self.assertFalse(again["bumped"])

    def test_dl147_missing_dropin_requires_the_written_by_marker(self):
        self.dropin.unlink()
        host = DropinHost(self.dropin)
        with self.assertRaises(mg.MigrateError) as caught:
            mg.cleanup_dropin_after_revoke(
                self.authority, read_freeze_document(self.authority), host=host,
                host_lock_path=str(self.host_lock),
            )
        self.assertEqual(caught.exception.code, "UNIT_DROPIN_CONFLICT")
        document = read_freeze_document(self.authority)
        document["systemd"]["dropin_written_by_mega2"] = False
        mg.write_pre_freeze_state(self.authority, document)
        result = mg.cleanup_dropin_after_revoke(
            self.authority, document, host=host, host_lock_path=str(self.host_lock),
        )
        self.assertEqual(result["dropin"]["phase"], "reloaded")
        self.assertEqual(host.show_calls, 1)

    def test_dl147_listed_dropin_refuses_before_reloaded(self):
        host = DropinHost(self.dropin, show_paths=str(self.dropin))
        with self.assertRaises(mg.MigrateError) as caught:
            mg.cleanup_dropin_after_revoke(
                self.authority, read_freeze_document(self.authority), host=host,
                host_lock_path=str(self.host_lock),
            )
        self.assertEqual(caught.exception.code, "UNIT_DROPIN_CONFLICT")
        self.assertEqual(host.show_calls, 1)
        self.assertEqual(read_freeze_document(self.authority)["systemd"]["dropin_unfreeze_phase"], "dir_synced")
        self.assertFalse(self.dropin.exists())

    def test_dl147_show_failure_leaves_dir_synced_with_one_probe(self):
        host = DropinHost(self.dropin, show_rc=1)
        with self.assertRaises(mg.MigrateError) as caught:
            mg.cleanup_dropin_after_revoke(
                self.authority, read_freeze_document(self.authority), host=host,
                host_lock_path=str(self.host_lock),
            )
        self.assertEqual(caught.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertEqual(host.show_calls, 1)
        self.assertEqual(host.reload_calls, 1)
        self.assertEqual(read_freeze_document(self.authority)["systemd"]["dropin_unfreeze_phase"], "dir_synced")

    def test_dl147_revoke_commit_vector_and_cli_gate_unchanged(self):
        secret = revoke_secret_fixture()
        self.assertEqual(
            mg.derive_revoke_commit(secret["target_id"], secret["target_challenge"], secret["revoke_secret"]),
            PLAN_COMMIT,
        )
        out, err = io.StringIO(), io.StringIO()
        code = mg.migrate_cli(["unfreeze", "--revoke-receipt", "/nonexistent"], out=out, err=err)
        self.assertEqual(code, 2)
        self.assertIn("MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED", err.getvalue())

    def test_dl147_missing_digest_refuses_and_keeps_the_file(self):
        for phase in ("frozen", "unlinking"):
            document = read_freeze_document(self.authority)
            document["systemd"].pop("frozen_unit_sha256", None)
            document["systemd"]["dropin_unfreeze_phase"] = phase
            mg.write_pre_freeze_state(self.authority, document)
            self.dropin.write_text("[Mount]\nOptions=rw\n", encoding="utf-8")
            host = DropinHost(self.dropin, host_lock=self.host_lock)
            with self.assertRaises(mg.MigrateError) as caught:
                self.restore(host)
            self.assertEqual(caught.exception.code, "UNIT_DROPIN_CONFLICT")
            self.assertTrue(self.dropin.is_file())
            self.assertEqual(self.dropin.read_text(encoding="utf-8"), "[Mount]\nOptions=rw\n")

    def test_dl147_pending_freeze_record_is_reconciled_before_retry(self):
        self.advance()

        def sync_fail_on_reloaded(directory):
            phase = read_freeze_document(self.authority)["systemd"].get("dropin_unfreeze_phase")
            if phase == "reloaded":
                raise OSError("freeze parent sync failed after reloaded")
            return mf.fsync_dir(directory)

        host = DropinHost(self.dropin, uuid="uuid-1", writable=False, host_lock=self.host_lock)
        with self.assertRaises(mg.MigrateError) as caught:
            self.restore(host, dir_sync=sync_fail_on_reloaded)
        self.assertEqual(caught.exception.code, "MANIFEST_SYNC_PENDING")
        self.assertIsInstance(caught.exception, mg.MigrateError)
        marker = mf.postdeploy_sync_marker(mg.freeze_state_path(self.authority))
        self.assertTrue(marker.exists())
        retry = self.restore(DropinHost(self.dropin, uuid="uuid-1", writable=True, host_lock=self.host_lock))
        self.assertTrue(retry["ok"])
        self.assertEqual(retry["dropin"]["phase"], "reloaded")
        self.assertFalse(marker.exists())
        self.assertFalse(self.dropin.exists())

        self.dropin_dir.mkdir(parents=True, exist_ok=True)
        self.dropin.write_text("[Mount]\nOptions=ro\n", encoding="utf-8")
        document = read_freeze_document(self.authority)
        document["systemd"]["dropin_unfreeze_phase"] = "frozen"
        document["systemd"]["frozen_unit_sha256"] = mg.file_digest(self.dropin)
        mg.write_pre_freeze_state(self.authority, document)

        def sync_fail_on_unlinking(directory):
            phase = read_freeze_document(self.authority)["systemd"].get("dropin_unfreeze_phase")
            if phase == "unlinking":
                raise OSError("freeze parent sync failed after unlinking")
            return mf.fsync_dir(directory)

        with self.assertRaises(mg.MigrateError) as unlinking:
            mg.cleanup_dropin_after_revoke(
                self.authority, read_freeze_document(self.authority),
                host=DropinHost(self.dropin, host_lock=self.host_lock),
                host_lock_path=str(self.host_lock), dir_sync=sync_fail_on_unlinking,
            )
        self.assertEqual(unlinking.exception.code, "MANIFEST_SYNC_PENDING")
        self.assertTrue(self.dropin.is_file())
        resumed = mg.cleanup_dropin_after_revoke(
            self.authority, read_freeze_document(self.authority),
            host=DropinHost(self.dropin, host_lock=self.host_lock),
            host_lock_path=str(self.host_lock),
        )
        self.assertEqual(resumed["dropin"]["phase"], "reloaded")
        self.assertFalse(self.dropin.exists())
        self.assertFalse(mf.postdeploy_sync_marker(mg.freeze_state_path(self.authority)).exists())

    def test_dl147_reentry_refuses_a_reappeared_dropin(self):
        payload = self.dropin.read_bytes()
        first = self.restore(DropinHost(self.dropin, uuid="uuid-1", writable=False, host_lock=self.host_lock))
        self.assertTrue(first["ok"])
        self.dropin_dir.mkdir(parents=True, exist_ok=True)
        self.dropin.write_bytes(payload)
        with self.assertRaises(mg.MigrateError) as reloaded:
            self.restore(DropinHost(self.dropin, uuid="uuid-1", writable=True, host_lock=self.host_lock))
        self.assertEqual(reloaded.exception.code, "UNIT_DROPIN_CONFLICT")
        self.assertTrue(self.dropin.is_file())

        document = read_freeze_document(self.authority)
        document["systemd"]["dropin_unfreeze_phase"] = "dir_synced"
        mg.write_pre_freeze_state(self.authority, document)
        with self.assertRaises(mg.MigrateError) as synced:
            self.restore(DropinHost(self.dropin, uuid="uuid-1", writable=True, host_lock=self.host_lock))
        self.assertEqual(synced.exception.code, "UNIT_DROPIN_CONFLICT")
        self.assertTrue(self.dropin.is_file())

    def test_dl147_unrelated_show_output_is_unprovable(self):
        host = DropinHost(
            self.dropin, uuid="uuid-1", writable=False, host_lock=self.host_lock,
            show_output="OtherProperty=value\n",
        )
        with self.assertRaises(mg.MigrateError) as caught:
            self.restore(host)
        self.assertEqual(caught.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertEqual(read_freeze_document(self.authority)["systemd"]["dropin_unfreeze_phase"], "dir_synced")
        empty = DropinHost(
            self.dropin, uuid="uuid-1", writable=True, host_lock=self.host_lock,
            show_output="DropInPaths=\n",
        )
        retry = self.restore(empty)
        self.assertTrue(retry["ok"])
        self.assertEqual(retry["dropin"]["phase"], "reloaded")

    def test_dl147_post_lock_reread_tamper_fsync_and_preexisting_dir(self):
        stale = read_freeze_document(self.authority)
        disk = read_freeze_document(self.authority)
        disk["systemd"]["dropin_unfreeze_phase"] = "reloaded"
        mg.write_pre_freeze_state(self.authority, disk)
        self.dropin.unlink()
        reread = mg.cleanup_dropin_after_revoke(
            self.authority, stale, host=DropinHost(self.dropin, host_lock=self.host_lock),
            host_lock_path=str(self.host_lock),
        )
        self.assertEqual(reread["dropin"]["phase"], "reloaded")
        self.assertTrue(reread["dropin"]["removed"])

        document = read_freeze_document(self.authority)
        document["systemd"]["dropin_unfreeze_phase"] = "frozen"
        document["systemd"]["frozen_unit_sha256"] = "0" * 64
        mg.write_pre_freeze_state(self.authority, document)
        self.dropin_dir.mkdir(parents=True, exist_ok=True)
        self.dropin.write_text("[Mount]\nOptions=ro\n", encoding="utf-8")
        with self.assertRaises(mg.MigrateError) as tampered:
            mg.cleanup_dropin_after_revoke(
                self.authority, read_freeze_document(self.authority),
                host=DropinHost(self.dropin, host_lock=self.host_lock),
                host_lock_path=str(self.host_lock),
            )
        self.assertEqual(tampered.exception.code, "UNIT_DROPIN_CONFLICT")
        self.assertTrue(self.dropin.is_file())

        document = read_freeze_document(self.authority)
        document["systemd"]["frozen_unit_sha256"] = mg.file_digest(self.dropin)
        document["systemd"]["dropin_unfreeze_phase"] = "frozen"
        mg.write_pre_freeze_state(self.authority, document)

        def failing_fsync(_directory):
            raise OSError("directory fsync failed")

        with self.assertRaises(mg.MigrateError) as fsync_caught:
            mg.cleanup_dropin_after_revoke(
                self.authority, read_freeze_document(self.authority),
                host=DropinHost(self.dropin, host_lock=self.host_lock),
                host_lock_path=str(self.host_lock), fsync_dir=failing_fsync,
            )
        self.assertEqual(fsync_caught.exception.code, "STORAGE_FENCE_UNPROVABLE")

        self.dropin_dir.mkdir(parents=True, exist_ok=True)
        self.dropin.write_text("[Mount]\nOptions=ro\n", encoding="utf-8")
        document = read_freeze_document(self.authority)
        document["systemd"]["dropin_dir_created_by_mega2"] = False
        document["systemd"]["dropin_unfreeze_phase"] = "frozen"
        document["systemd"]["frozen_unit_sha256"] = mg.file_digest(self.dropin)
        mg.write_pre_freeze_state(self.authority, document)
        kept = self.dropin_dir / "keep.conf"
        kept.write_text("[Unit]\n", encoding="utf-8")
        kept_result = mg.cleanup_dropin_after_revoke(
            self.authority, read_freeze_document(self.authority),
            host=DropinHost(self.dropin, host_lock=self.host_lock),
            host_lock_path=str(self.host_lock),
        )
        self.assertEqual(kept_result["dropin"]["phase"], "reloaded")
        self.assertTrue(self.dropin_dir.is_dir())
        self.assertTrue(kept.is_file())

    def test_dl147_dropin_phase_sync_error_is_migrate_error(self):
        calls = {"n": 0}

        def fail_later(directory):
            calls["n"] += 1
            if calls["n"] >= 3:
                raise OSError("later directory sync failed")
            return mf.fsync_dir(directory)

        with self.assertRaises(mg.MigrateError) as caught:
            self.restore(
                DropinHost(self.dropin, uuid="uuid-1", writable=False, host_lock=self.host_lock),
                dir_sync=fail_later,
            )
        self.assertEqual(caught.exception.code, "MANIFEST_SYNC_PENDING")
        self.assertNotIsInstance(caught.exception, mf.ManifestSyncError)


def read_freeze_document(root):
    return json.loads((Path(root) / mg.FREEZE_STATE_NAME).read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
