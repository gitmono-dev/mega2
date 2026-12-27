"""Wave 5D Part 2: DL-52 / DL-147 revoke-receipt advance and drop-in removal."""
import fcntl
import hashlib
import io
import json
import os
import signal
import stat
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_SCRIPTS))
from deploy_local.py import backup_restore as br
from deploy_local.py import manifest as mf
from deploy_local.py import migrator as mg

ed25519 = None
upd = None
if (_SCRIPTS / "deploy_local" / "py" / "ed25519_stdlib.py").is_file():
    from deploy_local.py import ed25519_stdlib as ed25519
if (_SCRIPTS / "deploy_local" / "py" / "updater.py").is_file():
    from deploy_local.py import updater as upd

SALTED_PROBE = {"has_salted_header": False, "header": "", "salt": "0102030405060708"}

RFC8032_VECTORS = (
    (
        "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60",
        "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a",
        "",
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b",
    ),
    (
        "4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb",
        "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c",
        "72",
        "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00",
    ),
    (
        "c5aa8df43f9f837bedb7442f31dcb7b166d38535076f094b85ce3a2e0b4458f7",
        "fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025",
        "af82",
        "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac18ff9b538d16f290ae67f760984dc6594a7c15e9716ed28dc027beceea1ec40a",
    ),
)


class FakePg:
    """Answers queries by SQL substring and records every statement."""

    def __init__(self, answers=None, default=()):
        self.answers = list(answers or [])
        self.default = list(default)
        self.queries = []
        self.executed = []

    def _rows(self, sql, params):
        for needle, rows in self.answers:
            if needle in sql:
                return list(rows(sql, params) if callable(rows) else rows)
        return list(self.default)

    def query(self, sql, params=()):
        self.queries.append((sql, tuple(params)))
        return self._rows(sql, tuple(params))

    def execute(self, sql, params=()):
        self.executed.append((sql, tuple(params)))
        return 1


def stats_rows(database, inserted=0, updated=0, deleted=0, reset="2026-12-01 00:00:00"):
    return [{
        "datname": database,
        "tup_inserted": inserted,
        "tup_updated": updated,
        "tup_deleted": deleted,
        "stats_reset": reset,
    }]


class FakeSignalModule:
    """Captures the SIGTERM handler registered by `install_sigterm_wipe`."""

    SIGTERM = 15

    def __init__(self):
        self.handlers = {}

    def signal(self, signum, handler):
        self.handlers[signum] = handler
        return None


class MutableSentinel:
    """A cross-storage sentinel whose digest the test can move."""

    def __init__(self, value="W"):
        self.value = value

    def digest(self):
        return hashlib.sha256(self.value.encode("utf-8")).hexdigest()


def export_gate_expectations():
    """The current export gate codes: closed in the card tree, opened after DL-114."""
    drill_open = bool(getattr(mg, "MIGRATE_DRILL_EXPORT_CLI_OPEN", False))
    cutover_switched = hasattr(mg, "MIGRATE_CUTOVER_CLI_OPEN")
    return {
        "drill": "DRILL_CONSISTENT_SOURCE_REQUIRED" if drill_open else "MIGRATE_EXPORT_NOT_YET_ENABLED",
        "cutover": "MIGRATE_CUTOVER_NOT_YET_ENABLED" if cutover_switched else "MIGRATE_EXPORT_NOT_YET_ENABLED",
    }


def revoke_gate_expectation():
    """The current revoke-receipt gate code: closed before DL-94, receipt-required after."""
    if bool(getattr(mg, "MIGRATE_REVOKE_RECEIPT_CLI_OPEN", False)):
        return "REVOKE_RECEIPT_REQUIRED"
    return "MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED"

def revoke_secret_fixture():
    return {"target_id": "target-001", "target_challenge": "challenge-abc", "revoke_secret": "s3cret-revoke"}


def revoke_commit_for(secret):
    return mg.derive_revoke_commit(secret["target_id"], secret["target_challenge"], secret["revoke_secret"])


def revoke_receipt(**overrides):
    secret = revoke_secret_fixture()
    receipt = dict(secret)
    receipt["revoke_commit"] = revoke_commit_for(secret)
    receipt.update(overrides)
    return receipt


def migrated_out_manifest(root, **overrides):
    receipt = revoke_receipt()
    grant = {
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
    document = {
        "manifest_version": 1,
        "project": "mega2",
        "deployment_id": "dep-0001",
        "generation": 4,
        "challenge_state": "migrated-out",
        "active_grant": grant,
    }
    document.update(overrides)
    path = Path(root) / "deployment-manifest.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)
    return path


class LvmHost:
    """Answers lvs/lvchange/blockdev from a tiny writable state machine."""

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
        self.authority = self.root / "authority"
        self.authority.mkdir(mode=0o700)
        self.manifest = migrated_out_manifest(self.authority)

    def tearDown(self):
        self.tmp.cleanup()

    def test_dl52_revoke_receipt_must_match_active_grant(self):
        document = mf.load_manifest(self.manifest)
        receipt = revoke_receipt()
        verified = mg.verify_revoke_receipt(receipt, document)
        self.assertEqual(verified["revoke_commit"], receipt["revoke_commit"])
        wrong_secret = dict(receipt)
        wrong_secret["revoke_secret"] = "other-secret"
        with self.assertRaises(mg.MigrateError) as caught:
            mg.verify_revoke_receipt(wrong_secret, document)
        self.assertEqual(caught.exception.code, "REVOKE_RECEIPT_MISMATCH")
        other_target = revoke_receipt(target_id="target-999")
        other_target["revoke_commit"] = revoke_commit_for(other_target)
        with self.assertRaises(mg.MigrateError) as caught_target:
            mg.verify_revoke_receipt(other_target, document)
        self.assertEqual(caught_target.exception.code, "REVOKE_RECEIPT_MISMATCH")
        stripped = dict(receipt)
        del stripped["revoke_secret"]
        with self.assertRaises(mg.MigrateError) as caught_invalid:
            mg.verify_revoke_receipt(stripped, document)
        self.assertEqual(caught_invalid.exception.code, "REVOKE_RECEIPT_INVALID")

    def test_dl52_advance_persists_revoke_unfreezing_and_bumps_generation_once(self):
        receipt = revoke_receipt()
        first = mg.advance_revoke_unfreezing(
            self.manifest, self.authority, receipt, tx_id="revoke-tx-1",
        )
        self.assertEqual(first["challenge_state"], "revoke_unfreezing")
        self.assertEqual(first["consumed_revoke_commit"], receipt["revoke_commit"])
        self.assertEqual(first["generation"], 5)
        self.assertTrue(first["bumped"])
        on_disk = mf.load_manifest(self.manifest)
        self.assertEqual(on_disk["challenge_state"], "revoke_unfreezing")
        self.assertEqual(on_disk["consumed_revoke_commit"], receipt["revoke_commit"])
        self.assertEqual(on_disk["generation"], 5)
        self.assertEqual(on_disk["active_grant"]["revoke_commit"], receipt["revoke_commit"])
        second = mg.advance_revoke_unfreezing(
            self.manifest, self.authority, receipt, tx_id="revoke-tx-1",
        )
        self.assertEqual(second["generation"], 5)
        self.assertFalse(second["bumped"])
        self.assertEqual(mf.load_manifest(self.manifest)["generation"], 5)
        wrong = revoke_receipt()
        wrong["revoke_secret"] = "another-secret"
        wrong["revoke_commit"] = revoke_commit_for(wrong)
        with self.assertRaises(mg.MigrateError) as caught:
            mg.advance_revoke_unfreezing(self.manifest, self.authority, wrong, tx_id="revoke-tx-2")
        self.assertEqual(caught.exception.code, "AUTHORITY_STATE_BLOCKED")

    def test_dl52_fsync_failure_restart_converges_without_second_bump(self):
        receipt = revoke_receipt()

        def failing_dir_sync(_directory):
            raise OSError("simulated directory fsync failure")

        with self.assertRaises(mf.ManifestSyncError):
            mg.advance_revoke_unfreezing(
                self.manifest, self.authority, receipt, tx_id="revoke-tx-1", dir_sync=failing_dir_sync,
            )
        self.assertTrue(mf.pending_sync(self.manifest))
        on_disk = mf.load_manifest(self.manifest)
        self.assertEqual(on_disk["generation"], 5)
        self.assertEqual(on_disk["challenge_state"], "revoke_unfreezing")
        env = {
            "HOME": str(self.root / "home"),
            "MEGA2_DEPLOY_DIR": str(self.root / "state"),
        }
        resumed = mg.resume_pending_revoke_unfreezing(
            self.manifest, receipt, tx_id="revoke-tx-1", env=env, home=env["HOME"],
            extra_roots=[str(self.authority.parent)],
        )
        self.assertTrue(resumed["rolled_forward"])
        self.assertEqual(resumed["generation"], 5)
        self.assertEqual(resumed["consumed_revoke_commit"], receipt["revoke_commit"])
        self.assertFalse(mf.pending_sync(self.manifest))
        converged = mf.load_manifest(self.manifest)
        self.assertEqual(converged["generation"], 5)
        self.assertEqual(mf.current_generation(converged), 5)

    def test_dl52_lvm_restore_verifies_three_readings(self):
        host = LvmHost(uuid="uuid-1", writable=False)
        document = {"lvm": {"lv_path": "/dev/vg0/data", "lv_uuid": "uuid-1"}}
        result = mg.restore_lvm_after_revoke(document, host=host)
        self.assertTrue(result["lvm"]["writable"])
        self.assertEqual(result["lvm"]["getro"], 0)
        self.assertEqual(result["lvm"]["lv_attr"], "-wi-ao----")
        self.assertTrue(all(result["readings"].values()))
        self.assertTrue(any(call[0] == "lvchange" for call in host.calls))
        mismatched = LvmHost(uuid="uuid-1", writable=False, mismatch=True)
        with self.assertRaises(mg.MigrateError) as caught:
            mg.restore_lvm_after_revoke(document, host=mismatched)
        self.assertEqual(caught.exception.code, "STORAGE_FENCE_UNPROVABLE")

    def test_dl52_fstab_restore_under_host_lock_and_unconditional_fsync(self):
        fstab = self.root / "fstab"
        fstab.write_text("/dev/disk1 /Volumes/Ext hfs rw 0 0\n", encoding="utf-8")
        owned = [{"source": "/dev/disk2", "mount_point": "/Volumes/mega2", "fs_type": "apfs",
                  "options": "ro"}]
        fstab.write_text(
            "/dev/disk1 /Volumes/Ext hfs rw 0 0\n/dev/disk2 /Volumes/mega2 apfs ro 0 0\n",
            encoding="utf-8",
        )
        before_entries = owned
        document = {"fstab": {"path": str(fstab), "owned_entries": owned, "created_by_mega2": False}}
        lock_path = self.root / "mega2-fstab.lock"
        result = mg.restore_fstab_after_revoke(
            document, host=LvmHost(), host_lock_path=str(lock_path),
        )
        self.assertTrue(result["fsynced"])
        self.assertEqual(result["host_lock"], str(lock_path))
        self.assertEqual(fstab.read_text(encoding="utf-8"), "/dev/disk1 /Volumes/Ext hfs rw 0 0\n")
        self.assertEqual(stat.S_IMODE(os.stat(lock_path).st_mode), 0o600)

        def failing_fsync(_directory):
            raise OSError("directory fsync failed")

        with self.assertRaises(mg.MigrateError) as caught:
            mg.restore_fstab_after_revoke(
                document, host=LvmHost(), host_lock_path=str(lock_path), fsync_dir=failing_fsync,
            )
        self.assertEqual(caught.exception.code, "STORAGE_FENCE_UNPROVABLE")

    def test_dl52_revoke_receipt_cli_stays_closed(self):
        out = io.StringIO()
        err = io.StringIO()
        code = mg.migrate_cli(["unfreeze", "--revoke-receipt", "/nonexistent"], out=out, err=err)
        self.assertEqual(code, 2)
        self.assertIn(revoke_gate_expectation(), err.getvalue())


def lock_is_held(path):
    fd = os.open(str(path), os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return True
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def freeze_state_document(systemd):
    return mg.build_pre_freeze_state(
        tx_id="freeze-tx-1",
        project="mega2",
        freeze_seq=2,
        services={"mega2": mg.absent_service_tuple("mega2")},
        freeze_manifest={
            "external_pg": {
                "lock_state": {
                    "apply_order": ["mega2"],
                    "lock_phase": "unmodified",
                    "maintenance_db": "postgres",
                    "databases": {"mega2": {"orig_managed_db_acl": None, "orig_managed_db_settings": []}},
                },
            },
            "mount_groups": {},
            "binds": [],
            "ports": {},
        },
        systemd=systemd,
    )


def advanced_manifest(authority, receipt):
    path = migrated_out_manifest(authority)
    mg.advance_revoke_unfreezing(path, authority, receipt, tx_id="revoke-tx-1")
    return path


class DropinHost:
    """Answers `systemctl daemon-reload` and `systemctl show -p DropInPaths`."""

    def __init__(self, dropin_path, lock_path=None, show_result=None):
        self.dropin_path = str(dropin_path)
        self.lock_path = lock_path
        self.show_result = show_result
        self.calls = []
        self.daemon_reloaded = False
        self.lock_held = []

    def run(self, argv):
        argv = [str(part) for part in argv]
        self.calls.append(argv)
        if self.lock_path is not None:
            self.lock_held.append(lock_is_held(self.lock_path))
        if argv[:2] == ["systemctl", "daemon-reload"]:
            self.daemon_reloaded = True
            return 0, "", ""
        if argv[:2] == ["systemctl", "show"]:
            if self.show_result is not None:
                return self.show_result
            return 0, "DropInPaths=\n", ""
        return 0, "", ""


def dropin_free_freeze_document(root, *, with_dropin=True):
    systemd_dir = Path(root) / "systemd"
    systemd_dir.mkdir(parents=True, exist_ok=True)
    dropin_dir = systemd_dir / "mega2-.mount.d"
    dropin_dir.mkdir(parents=True, exist_ok=True)
    dropin_path = dropin_dir / "99-mega2-freeze.conf"
    dropin_path.write_text("[Mount]\nOptions=ro\n", encoding="utf-8")
    digest = hashlib.sha256(dropin_path.read_bytes()).hexdigest()
    document = {
        "systemd": {
            "unit_name": "mega2-.mount",
            "dropin_path": str(dropin_path) if with_dropin else None,
            "dropin_dir": str(dropin_dir),
            "dropin_written_by_mega2": True,
            "dropin_dir_created_by_mega2": True,
            "frozen_unit_sha256": digest,
            "systemd_dir": str(systemd_dir),
        }
    }
    return document, dropin_path, dropin_dir


class D147RevokeDropinTests(unittest.TestCase):
    def prepare(self, tmp, *, advance=True):
        authority = Path(tmp) / "authority"
        authority.mkdir(mode=0o700)
        partial, dropin_path, dropin_dir = dropin_free_freeze_document(tmp)
        document = freeze_state_document(partial["systemd"])
        mg.write_pre_freeze_state(authority, document)
        receipt = revoke_receipt()
        manifest = migrated_out_manifest(authority)
        if advance:
            mg.advance_revoke_unfreezing(manifest, authority, receipt, tx_id="revoke-tx-1")
        return authority, document, dropin_path, dropin_dir, manifest, receipt

    def test_dl147_dropin_removed_through_five_states_under_host_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            authority, document, dropin_path, dropin_dir, manifest, receipt = self.prepare(tmp)
            self.assertTrue(dropin_path.exists())
            lock_path = Path(tmp) / "host.lock"
            host = DropinHost(dropin_path, lock_path=lock_path)
            held = []

            def watching_sync(directory):
                held.append(lock_is_held(lock_path))

            result = mg.cleanup_dropin_after_revoke(
                document, authority_root=str(authority), host=host,
                host_lock_path=str(lock_path), dir_sync=watching_sync,
                manifest_path=manifest, consumed_revoke_commit=receipt["revoke_commit"],
            )
            self.assertEqual(result["phase"], "reloaded")
            self.assertEqual(result["phases"], ["frozen", "unlinking", "unlinked", "dir_synced", "reloaded"])
            self.assertEqual(result["host_lock"], str(lock_path))
            self.assertFalse(dropin_path.exists())
            self.assertFalse(dropin_dir.exists())
            self.assertTrue(host.daemon_reloaded)
            self.assertTrue(host.lock_held and all(host.lock_held))
            self.assertTrue(held and all(held))
            self.assertFalse(lock_is_held(lock_path))
            state = json.loads((authority / mg.FREEZE_STATE_NAME).read_text(encoding="utf-8"))
            self.assertEqual(state["systemd"]["dropin_unfreeze_phase"], "reloaded")
            self.assertEqual(stat.S_IMODE(os.stat(lock_path).st_mode), 0o600)
            again = mg.cleanup_dropin_after_revoke(
                document, authority_root=str(authority), host=host,
                host_lock_path=str(lock_path), dir_sync=lambda _d: None,
                manifest_path=manifest,
            )
            self.assertEqual(again["phases"], ["reloaded"])

    def test_dl147_composed_revoke_removes_dropin_after_advance(self):
        with tempfile.TemporaryDirectory() as tmp:
            authority, _document, dropin_path, dropin_dir, manifest, receipt = self.prepare(tmp, advance=False)
            host = DropinHost(dropin_path)
            result = mg.revoke_cold_fencing_restore(
                manifest, authority, receipt, tx_id="revoke-tx-1", host=host,
                host_lock_path=str(Path(tmp) / "host.lock"), dir_sync=lambda _d: None,
            )
            self.assertTrue(result["ok"])
            self.assertEqual(result["challenge_state"], "revoke_unfreezing")
            self.assertEqual(result["generation"], 5)
            self.assertFalse(dropin_path.exists())
            self.assertFalse(dropin_dir.exists())
            self.assertEqual(result["dropin"]["phase"], "reloaded")
            self.assertEqual(mf.load_manifest(manifest)["challenge_state"], "revoke_unfreezing")
            self.assertTrue(any(call[:2] == ["systemctl", "daemon-reload"] for call in host.calls))

    def test_dl147_cleanup_refuses_before_revoke_advance_and_on_pending_sync(self):
        with tempfile.TemporaryDirectory() as tmp:
            authority, document, dropin_path, _dropin_dir, manifest, receipt = self.prepare(tmp, advance=False)
            host = DropinHost(dropin_path)
            with self.assertRaises(mg.MigrateError) as blocked:
                mg.cleanup_dropin_after_revoke(
                    document, authority_root=str(authority), host=host,
                    host_lock_path=str(Path(tmp) / "host.lock"), dir_sync=lambda _d: None,
                    manifest_path=manifest,
                )
            self.assertEqual(blocked.exception.code, "AUTHORITY_STATE_BLOCKED")
            self.assertTrue(dropin_path.exists())
            self.assertEqual(host.calls, [])

            def failing_dir_sync(_directory):
                raise OSError("simulated directory fsync failure")

            with self.assertRaises(mf.ManifestSyncError):
                mg.revoke_cold_fencing_restore(
                    manifest, authority, receipt, tx_id="revoke-tx-1", host=host,
                    host_lock_path=str(Path(tmp) / "host.lock"), dir_sync=failing_dir_sync,
                )
            self.assertTrue(mf.pending_sync(manifest))
            self.assertTrue(dropin_path.exists())
            wrong = revoke_receipt()
            wrong["revoke_secret"] = "other-secret"
            wrong["revoke_commit"] = revoke_commit_for(wrong)
            with self.assertRaises(mg.MigrateError) as rejected:
                mg.revoke_cold_fencing_restore(
                    manifest, authority, wrong, tx_id="revoke-tx-2", host=host,
                    host_lock_path=str(Path(tmp) / "host.lock"),
                )
            self.assertIn(rejected.exception.code, ("REVOKE_RECEIPT_MISMATCH", "AUTHORITY_STATE_BLOCKED"))
            self.assertTrue(dropin_path.exists())

    def test_dl147_dropin_phase_trace_is_monotonic(self):
        with tempfile.TemporaryDirectory() as tmp:
            authority, document, dropin_path, _dropin_dir, manifest, receipt = self.prepare(tmp)
            document["systemd"]["dropin_unfreeze_phase"] = "unlinked"
            mg.write_pre_freeze_state(authority, document)
            dropin_path.unlink()
            host = DropinHost(dropin_path)
            result = mg.cleanup_dropin_after_revoke(
                document, authority_root=str(authority), host=host,
                host_lock_path=str(Path(tmp) / "host.lock"), dir_sync=lambda _d: None,
                manifest_path=manifest, consumed_revoke_commit=receipt["revoke_commit"],
            )
            self.assertEqual(result["phases"], ["unlinked", "dir_synced", "reloaded"])
            trace = mg.assert_dropin_phase_monotonic(result["phases"])
            self.assertTrue(trace["monotonic"])
            with self.assertRaises(mg.MigrateError) as caught:
                mg.assert_dropin_phase_monotonic(("frozen", "unlinked", "unlinking"))
            self.assertEqual(caught.exception.code, "UNIT_DROPIN_CONFLICT")

    def test_dl147_dropin_changed_after_freeze_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            authority, document, dropin_path, _dropin_dir, manifest, _receipt = self.prepare(tmp)
            dropin_path.write_text("[Mount]\nOptions=rw\n", encoding="utf-8")
            host = DropinHost(dropin_path)
            with self.assertRaises(mg.MigrateError) as caught:
                mg.cleanup_dropin_after_revoke(
                    document, authority_root=str(authority), host=host,
                    host_lock_path=str(Path(tmp) / "host.lock"), dir_sync=lambda _d: None,
                    manifest_path=manifest,
                )
            self.assertEqual(caught.exception.code, "UNIT_DROPIN_CONFLICT")
            self.assertTrue(dropin_path.exists())
            document["systemd"].pop("frozen_unit_sha256")
            mg.write_pre_freeze_state(authority, document)
            dropin_path.write_text("[Mount]\nOptions=ro\n", encoding="utf-8")
            with self.assertRaises(mg.MigrateError) as missing:
                mg.cleanup_dropin_after_revoke(
                    document, authority_root=str(authority), host=host,
                    host_lock_path=str(Path(tmp) / "host.lock"), dir_sync=lambda _d: None,
                    manifest_path=manifest,
                )
            self.assertEqual(missing.exception.code, "UNIT_DROPIN_CONFLICT")
            self.assertTrue(dropin_path.exists())

    def test_dl147_failed_show_and_reappeared_dropin_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            authority, document, dropin_path, dropin_dir, manifest, _receipt = self.prepare(tmp)
            host = DropinHost(dropin_path, show_result=(1, "", "unit unavailable"))
            with self.assertRaises(mg.MigrateError) as failed:
                mg.cleanup_dropin_after_revoke(
                    document, authority_root=str(authority), host=host,
                    host_lock_path=str(Path(tmp) / "host.lock"), dir_sync=lambda _d: None,
                    manifest_path=manifest,
                )
            self.assertEqual(failed.exception.code, "STORAGE_FENCE_UNPROVABLE")
            state = json.loads((authority / mg.FREEZE_STATE_NAME).read_text(encoding="utf-8"))
            self.assertEqual(state["systemd"]["dropin_unfreeze_phase"], "dir_synced")
            host.show_result = None
            finished = mg.cleanup_dropin_after_revoke(
                document, authority_root=str(authority), host=host,
                host_lock_path=str(Path(tmp) / "host.lock"), dir_sync=lambda _d: None,
                manifest_path=manifest,
            )
            self.assertEqual(finished["phase"], "reloaded")
            dropin_dir.mkdir(parents=True, exist_ok=True)
            dropin_path.write_text("[Mount]\nOptions=ro\n", encoding="utf-8")
            with self.assertRaises(mg.MigrateError) as residue:
                mg.cleanup_dropin_after_revoke(
                    document, authority_root=str(authority), host=host,
                    host_lock_path=str(Path(tmp) / "host.lock"), dir_sync=lambda _d: None,
                    manifest_path=manifest,
                )
            self.assertEqual(residue.exception.code, "UNIT_DROPIN_CONFLICT")
            self.assertTrue(dropin_path.exists())

    def test_dl147_revoke_receipt_cli_still_closed(self):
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
