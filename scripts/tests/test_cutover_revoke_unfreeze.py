"""Wave 5D Part 2: DL-52 / DL-147 revoke-receipt advance and drop-in removal."""
import fcntl
import hashlib
import io
import json
import os
import shutil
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
import subprocess
from unittest import mock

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




_ROOT = Path(__file__).resolve().parents[2]


SCRIPT = _ROOT / "deploy-local.sh"


PLAN_COMMIT = hashlib.sha256(b"revoke:target-001challenge-abcs3cret-revoke").hexdigest()


def setUpModule():
    """No test may resolve, let alone unfreeze, a real deployment of this machine."""
    deploy = tempfile.mkdtemp()
    unittest.addModuleCleanup(shutil.rmtree, deploy, True)
    patcher = mock.patch.dict(os.environ, {"MEGA2_DEPLOY_DIR": deploy})
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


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
    write_owned_pre_freeze(root, document)
    return document


def read_freeze_document(root):
    return json.loads((Path(root) / mg.FREEZE_STATE_NAME).read_text(encoding="utf-8"))


class AnchoredAuthorityDocker:
    """Label-anchored Docker evidence for the settled R2F write-authority contract.

    Answers the authority container/volume inspects with `mf.expected_labels`,
    reports empty successful image/container/volume listings, records every
    call, and delegates anything else to an optional inner fake.
    """

    def __init__(self, authority_root, deployment_id, project="mega2", inner=None):
        self.authority_root = str(authority_root)
        self.deployment_id = str(deployment_id)
        self.project = str(project)
        self.inner = inner
        self.authority_calls = []

    def _labels(self):
        return mf.expected_labels(self.project, self.deployment_id, self.authority_root)

    def authority_answer(self, args):
        name = mf.AUTH_NAME_PREFIX + self.project
        if args[:1] == ("inspect",) and args and args[-1] == name:
            return 0, json.dumps([{
                "Id": "a" * 64,
                "Config": {"Labels": self._labels()},
                "State": {"Running": True},
                "HostConfig": {"RestartPolicy": {"Name": "always"}},
                "Mounts": [{"Type": "volume", "Name": name, "Destination": mf.PIN_MOUNT_TARGET, "RW": False}],
            }]), ""
        if args[:2] == ("volume", "inspect") and args[-1] == name:
            return 0, json.dumps([{"Name": name, "Labels": self._labels()}]), ""
        if args[:1] in (("images",), ("ps",)) or args[:2] in (("image", "ls"), ("container", "ls"), ("volume", "ls")):
            return 0, "", ""
        return None

    def run(self, *args):
        args = tuple(args[0]) if len(args) == 1 and isinstance(args[0], (list, tuple)) else tuple(args)
        answer = self.authority_answer(args)
        if answer is not None:
            self.authority_calls.append(args)
            return answer
        if self.inner is not None:
            return self.inner.run(*args)
        return 1, "", "Error: No such object: %s" % (args[-1] if args else "")

    def __getattr__(self, name):
        inner = self.__dict__.get("inner")
        if inner is None:
            raise AttributeError(name)
        return getattr(inner, name)


def provision_write_authority(testcase, authority_root, deployment_id, project="mega2", inner=None):
    """Give one test a private local authority record plus anchored Docker evidence."""
    if Path(str(authority_root)).parent.name == "secrets":
        # Production layout `<deploy>/secrets/<project>`: the record lives in
        # `<deploy>/.mega2-local-authority`, so roots never share one record.
        if not getattr(testcase, "_local_authority_env_cleared", False):
            testcase.enterContext(mock.patch.dict(os.environ))
            os.environ.pop("MEGA2_LOCAL_AUTHORITY_DIR", None)
            testcase._local_authority_env_cleared = True
        local = None
    else:
        local = getattr(testcase, "_local_authority_dir", None)
    if local is None and Path(str(authority_root)).parent.name != "secrets":
        local = Path(tempfile.mkdtemp(dir=os.environ.get("TMPDIR")))
        testcase.addCleanup(shutil.rmtree, local, True)
        testcase.enterContext(mock.patch.dict(os.environ, {"MEGA2_LOCAL_AUTHORITY_DIR": str(local)}))
        testcase._local_authority_dir = local
    docker = AnchoredAuthorityDocker(authority_root, deployment_id, project=project, inner=inner)
    mf.establish_local_authority_record(deployment_id, project, str(authority_root), docker)
    return docker


def write_owned_pre_freeze(authority, document):
    """Write the pre-freeze fence with the identity export stamps (op/project/root).

    The settled residual-fence check only lets the unfreeze/revoke recovery ops
    re-enter a pre-freeze record whose op, project and authority_root match.
    """
    document["op"] = "migrate_export"
    document["authority_root"] = str(authority)
    return mg.write_pre_freeze_state(authority, document)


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
    return {
        "target_id": "target-001",
        "target_challenge": "challenge-abc",
        "revoke_secret": "s3cret-revoke",
    }


def revoke_commit_for(secret):
    return mg.derive_revoke_commit(secret["target_id"], secret["target_challenge"], secret["revoke_secret"])


def revoke_receipt(**overrides):
    secret = revoke_secret_fixture()
    receipt = dict(secret)
    receipt["revoke_commit"] = PLAN_COMMIT
    receipt.update(overrides)
    return receipt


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
        self.docker = provision_write_authority(self, self.authority, "dep-0001")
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
            "docker": self.docker,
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
                    self.manifest, self.authority, revoke_receipt(), tx_id="revoke-tx-1", docker=self.docker,
                    host=LvmHost(), host_lock_path=str(self.host_lock),
                    env=self.lock_env, home=self.lock_env["HOME"],
                )
            self.assertEqual(busy.exception.code, "AUTHORITY_LOCK_BUSY")
            self.assertEqual(self.manifest.read_bytes(), before)
        finally:
            upd.release_dual_lock(held)
        host = LvmHost(uuid="uuid-1", writable=False)
        result = mg.revoke_cold_fencing_restore(
            self.manifest, self.authority, revoke_receipt(), tx_id="revoke-tx-1", docker=self.docker,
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
                self.manifest, self.authority, revoke_receipt(), tx_id="revoke-tx-1", docker=self.docker,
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
            write_owned_pre_freeze(self.authority, state)
            before = self.manifest.read_bytes()
            host = LvmHost()
            with self.assertRaises(mg.MigrateError) as caught:
                mg.revoke_cold_fencing_restore(
                    self.manifest, self.authority, revoke_receipt(), tx_id="revoke-tx-1", docker=self.docker,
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
                self.manifest, self.authority, revoke_receipt(revoke_secret="wrong"), tx_id="revoke-tx-1", docker=self.docker,
                host=host, host_lock_path=str(self.host_lock),
                env=self.lock_env, home=self.lock_env["HOME"],
            )
        self.assertEqual(host.calls, [])
        self.assertEqual(self.fstab.read_bytes(), before)

        def failing_sync(_directory):
            raise OSError("sync pending")

        with self.assertRaises(mg.MigrateError):
            mg.revoke_cold_fencing_restore(
                self.manifest, self.authority, revoke_receipt(), tx_id="revoke-tx-1", docker=self.docker,
                host=host, host_lock_path=str(self.host_lock), dir_sync=failing_sync,
                env=self.lock_env, home=self.lock_env["HOME"],
            )
        self.assertEqual(host.calls, [])
        self.assertEqual(self.fstab.read_bytes(), before)
        result = mg.revoke_cold_fencing_restore(
            self.manifest, self.authority, revoke_receipt(), tx_id="revoke-tx-1", docker=self.docker,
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

    def test_dl52_revoke_receipt_cli_is_open_post_127(self):
        self.assertIs(mg.MIGRATE_REVOKE_RECEIPT_CLI_OPEN, True)
        self.assertIsNone(mg.migrate_gate_refusal_code("migrate unfreeze revoke-receipt"))
        before = self.manifest.read_bytes()
        out = io.StringIO()
        err = io.StringIO()
        code = mg.migrate_cli(["unfreeze", "--revoke-receipt", "/nonexistent"], out=out, err=err)
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "REVOKE_RECEIPT_REQUIRED")
        self.assertNotIn("MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED", err.getvalue())
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(self.manifest.read_bytes(), before)
        with mock.patch.object(mg, "MIGRATE_REVOKE_RECEIPT_CLI_OPEN", False):
            closed_err = io.StringIO()
            closed = mg.migrate_cli(["unfreeze", "--revoke-receipt", "/nonexistent"], out=io.StringIO(), err=closed_err)
        self.assertEqual(closed, 2)
        self.assertEqual(json.loads(closed_err.getvalue())["error"]["code"], "MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED")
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
            env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL,
        )
        self.assertEqual(ran.returncode, 2, ran.stdout + ran.stderr)
        self.assertIn("REVOKE_RECEIPT_REQUIRED", ran.stdout + ran.stderr)
        self.assertNotIn("MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED", ran.stdout + ran.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", ran.stdout + ran.stderr)
        self.assertEqual(sorted(path.name for path in Path(env["HOME"]).iterdir()), [])
        self.assertFalse(Path(env["MEGA2_DEPLOY_DIR"]).exists())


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


class DropinHost(LvmHost):
    """systemd host double for both DL-147 replays.

    `host_lock`/`lock_observations` probe the lock with a fresh flock per call;
    `lock_path`/`lock_held` record `lock_is_held` per systemctl call. A non-None
    `show_result` (settable) is returned verbatim by `systemctl show`.
    """

    def __init__(self, dropin_path, *, show_rc=0, show_paths="", host_lock=None, show_output=None,
                 lock_path=None, show_result=None, **kwargs):
        super().__init__(**kwargs)
        self.dropin_path = str(dropin_path)
        self.show_rc = show_rc
        self.show_paths = show_paths
        self.show_output = show_output
        self.show_result = show_result
        self.host_lock = None if host_lock is None else str(host_lock)
        self.lock_path = None if lock_path is None else str(lock_path)
        self.show_calls = 0
        self.reload_calls = 0
        self.lock_observations = []
        self.lock_held = []
        self.daemon_reloaded = False

    def record_lock(self):
        if not self.lock_path:
            return
        self.lock_held.append(Path(self.lock_path).exists() and lock_is_held(self.lock_path))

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
            self.record_lock()
            self.reload_calls += 1
            self.daemon_reloaded = True
            self.calls.append(argv)
            return 0, "", ""
        if argv[:2] == ["systemctl", "show"]:
            self.observe_lock("show")
            self.record_lock()
            self.show_calls += 1
            self.calls.append(argv)
            if self.show_result is not None:
                return tuple(self.show_result)
            if self.show_rc != 0:
                return self.show_rc, "", "unit unavailable"
            if self.show_output is not None:
                return 0, self.show_output, ""
            return 0, "DropInPaths=" + self.show_paths + "\n", ""
        return super().run(argv)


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
        write_owned_pre_freeze(authority, document)
        receipt = revoke_receipt()
        manifest = migrated_out_manifest(authority)
        # Each prepared authority root gets its own local authority record.
        self._local_authority_dir = None
        self.docker = provision_write_authority(self, authority, "dep-0001")
        if advance:
            mg.advance_revoke_unfreezing(manifest, authority, receipt, tx_id="revoke-tx-1", docker=self.docker)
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
                manifest, authority, receipt, tx_id="revoke-tx-1", host=host, docker=self.docker,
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

            # The revoke surface converts the manifest sync failure into a
            # MigrateError (same contract as test_dl147_pending_sync_retry_*).
            with self.assertRaises(mg.MigrateError) as pending:
                mg.revoke_cold_fencing_restore(
                    manifest, authority, receipt, tx_id="revoke-tx-1", host=host, docker=self.docker,
                    host_lock_path=str(Path(tmp) / "host.lock"), dir_sync=failing_dir_sync,
                )
            self.assertEqual(pending.exception.code, "MANIFEST_DIR_SYNC_PENDING")
            self.assertTrue(mf.pending_sync(manifest))
            self.assertTrue(dropin_path.exists())
            wrong = revoke_receipt()
            wrong["revoke_secret"] = "other-secret"
            wrong["revoke_commit"] = revoke_commit_for(wrong)
            with self.assertRaises(mg.MigrateError) as rejected:
                mg.revoke_cold_fencing_restore(
                    manifest, authority, wrong, tx_id="revoke-tx-2", host=host, docker=self.docker,
                    host_lock_path=str(Path(tmp) / "host.lock"),
                )
            self.assertIn(rejected.exception.code, ("REVOKE_RECEIPT_MISMATCH", "AUTHORITY_STATE_BLOCKED"))
            self.assertTrue(dropin_path.exists())

    def test_dl147_dropin_phase_trace_is_monotonic(self):
        with tempfile.TemporaryDirectory() as tmp:
            authority, document, dropin_path, _dropin_dir, manifest, receipt = self.prepare(tmp)
            document["systemd"]["dropin_unfreeze_phase"] = "unlinked"
            write_owned_pre_freeze(authority, document)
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
            write_owned_pre_freeze(authority, document)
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

    def test_dl147_revoke_receipt_cli_is_open_post_127(self):
        self.assertIs(mg.MIGRATE_REVOKE_RECEIPT_CLI_OPEN, True)
        out = io.StringIO()
        err = io.StringIO()
        code = mg.migrate_cli(["unfreeze", "--revoke-receipt", "/nonexistent"], out=out, err=err)
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "REVOKE_RECEIPT_REQUIRED")
        self.assertNotIn("MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED", err.getvalue())
        self.assertEqual(out.getvalue(), "")
        with mock.patch.object(mg, "MIGRATE_REVOKE_RECEIPT_CLI_OPEN", False):
            closed_err = io.StringIO()
            closed = mg.migrate_cli(["unfreeze", "--revoke-receipt", "/nonexistent"], out=io.StringIO(), err=closed_err)
        self.assertEqual(closed, 2)
        self.assertEqual(json.loads(closed_err.getvalue())["error"]["code"], "MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED")
        self.assertNotIn("REVOKE_RECEIPT_REQUIRED", closed_err.getvalue())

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
        write_owned_pre_freeze(self.authority, document)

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
            "docker": self.docker,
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
        # DL-94: the drop-in is removable only after the durable revoke_unfreezing advance.
        self.advance()
        self.dropin.unlink()
        host = DropinHost(self.dropin)
        with self.assertRaises(mg.MigrateError) as caught:
            mg.cleanup_dropin_after_revoke(
                read_freeze_document(self.authority), authority_root=self.authority, host=host,
                host_lock_path=str(self.host_lock),
            )
        self.assertEqual(caught.exception.code, "UNIT_DROPIN_CONFLICT")
        document = read_freeze_document(self.authority)
        document["systemd"]["dropin_written_by_mega2"] = False
        write_owned_pre_freeze(self.authority, document)
        result = mg.cleanup_dropin_after_revoke(
            document, authority_root=self.authority, host=host, host_lock_path=str(self.host_lock),
        )
        self.assertEqual(result["dropin"]["phase"], "reloaded")
        self.assertEqual(host.show_calls, 1)

    def test_dl147_listed_dropin_refuses_before_reloaded(self):
        # DL-94: the drop-in is removable only after the durable revoke_unfreezing advance.
        self.advance()
        host = DropinHost(self.dropin, show_paths=str(self.dropin))
        with self.assertRaises(mg.MigrateError) as caught:
            mg.cleanup_dropin_after_revoke(
                read_freeze_document(self.authority), authority_root=self.authority, host=host,
                host_lock_path=str(self.host_lock),
            )
        self.assertEqual(caught.exception.code, "UNIT_DROPIN_CONFLICT")
        self.assertEqual(host.show_calls, 1)
        self.assertEqual(read_freeze_document(self.authority)["systemd"]["dropin_unfreeze_phase"], "dir_synced")
        self.assertFalse(self.dropin.exists())

    def test_dl147_show_failure_leaves_dir_synced_with_one_probe(self):
        # DL-94: the drop-in is removable only after the durable revoke_unfreezing advance.
        self.advance()
        host = DropinHost(self.dropin, show_rc=1)
        with self.assertRaises(mg.MigrateError) as caught:
            mg.cleanup_dropin_after_revoke(
                read_freeze_document(self.authority), authority_root=self.authority, host=host,
                host_lock_path=str(self.host_lock),
            )
        self.assertEqual(caught.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertEqual(host.show_calls, 1)
        self.assertEqual(host.reload_calls, 1)
        self.assertEqual(read_freeze_document(self.authority)["systemd"]["dropin_unfreeze_phase"], "dir_synced")

    def test_dl147_revoke_commit_vector_and_cli_gate_open_post_127(self):
        secret = revoke_secret_fixture()
        self.assertEqual(
            mg.derive_revoke_commit(secret["target_id"], secret["target_challenge"], secret["revoke_secret"]),
            PLAN_COMMIT,
        )
        dropin_before = self.dropin.read_bytes()
        out, err = io.StringIO(), io.StringIO()
        code = mg.migrate_cli(["unfreeze", "--revoke-receipt", "/nonexistent"], out=out, err=err)
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "REVOKE_RECEIPT_REQUIRED")
        self.assertNotIn("MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED", err.getvalue())
        self.assertEqual(self.dropin.read_bytes(), dropin_before)
        self.assertNotIn("dropin_unfreeze_phase", read_freeze_document(self.authority)["systemd"])
        with mock.patch.object(mg, "MIGRATE_REVOKE_RECEIPT_CLI_OPEN", False):
            closed_err = io.StringIO()
            closed = mg.migrate_cli(["unfreeze", "--revoke-receipt", "/nonexistent"], out=io.StringIO(), err=closed_err)
        self.assertEqual(closed, 2)
        self.assertEqual(json.loads(closed_err.getvalue())["error"]["code"], "MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED")

    def test_dl147_missing_digest_refuses_and_keeps_the_file(self):
        for phase in ("frozen", "unlinking"):
            document = read_freeze_document(self.authority)
            document["systemd"].pop("frozen_unit_sha256", None)
            document["systemd"]["dropin_unfreeze_phase"] = phase
            write_owned_pre_freeze(self.authority, document)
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
        # A fresh frozen drop-in: drop the per-unit journal the finished run left
        # at `reloaded`, so the restaged record is the only phase authority.
        document["systemd"].pop("dropin_units", None)
        write_owned_pre_freeze(self.authority, document)

        def sync_fail_on_unlinking(directory):
            phase = read_freeze_document(self.authority)["systemd"].get("dropin_unfreeze_phase")
            if phase == "unlinking":
                raise OSError("freeze parent sync failed after unlinking")
            return mf.fsync_dir(directory)

        with self.assertRaises(mg.MigrateError) as unlinking:
            mg.cleanup_dropin_after_revoke(
                read_freeze_document(self.authority), authority_root=self.authority,
                host=DropinHost(self.dropin, host_lock=self.host_lock),
                host_lock_path=str(self.host_lock), dir_sync=sync_fail_on_unlinking,
            )
        self.assertEqual(unlinking.exception.code, "MANIFEST_SYNC_PENDING")
        self.assertTrue(self.dropin.is_file())
        resumed = mg.cleanup_dropin_after_revoke(
            read_freeze_document(self.authority), authority_root=self.authority,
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
        write_owned_pre_freeze(self.authority, document)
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
        # DL-94: the drop-in is removable only after the durable revoke_unfreezing advance.
        self.advance()
        stale = read_freeze_document(self.authority)
        disk = read_freeze_document(self.authority)
        disk["systemd"]["dropin_unfreeze_phase"] = "reloaded"
        # A durable `reloaded` record carries the fsync proofs the earlier phases
        # wrote, and means the file and the mega2-created dir are gone.
        disk["systemd"]["dropin_dir_fsynced"] = True
        disk["systemd"]["systemd_dir_fsynced"] = True
        disk["systemd"]["dropin_paths_on_host"] = []
        write_owned_pre_freeze(self.authority, disk)
        self.dropin.unlink()
        self.dropin_dir.rmdir()
        reread = mg.cleanup_dropin_after_revoke(
            stale, authority_root=self.authority, host=DropinHost(self.dropin, host_lock=self.host_lock),
            host_lock_path=str(self.host_lock),
        )
        self.assertEqual(reread["dropin"]["phase"], "reloaded")
        self.assertTrue(reread["dropin"]["removed"])

        document = read_freeze_document(self.authority)
        document["systemd"]["dropin_unfreeze_phase"] = "frozen"
        document["systemd"]["frozen_unit_sha256"] = "0" * 64
        write_owned_pre_freeze(self.authority, document)
        self.dropin_dir.mkdir(parents=True, exist_ok=True)
        self.dropin.write_text("[Mount]\nOptions=ro\n", encoding="utf-8")
        with self.assertRaises(mg.MigrateError) as tampered:
            mg.cleanup_dropin_after_revoke(
                read_freeze_document(self.authority), authority_root=self.authority,
                host=DropinHost(self.dropin, host_lock=self.host_lock),
                host_lock_path=str(self.host_lock),
            )
        self.assertEqual(tampered.exception.code, "UNIT_DROPIN_CONFLICT")
        self.assertTrue(self.dropin.is_file())

        document = read_freeze_document(self.authority)
        document["systemd"]["frozen_unit_sha256"] = mg.file_digest(self.dropin)
        document["systemd"]["dropin_unfreeze_phase"] = "frozen"
        write_owned_pre_freeze(self.authority, document)

        def failing_fsync(_directory):
            raise OSError("directory fsync failed")

        with self.assertRaises(mg.MigrateError) as fsync_caught:
            mg.cleanup_dropin_after_revoke(
                read_freeze_document(self.authority), authority_root=self.authority,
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
        write_owned_pre_freeze(self.authority, document)
        kept = self.dropin_dir / "keep.conf"
        kept.write_text("[Unit]\n", encoding="utf-8")
        kept_result = mg.cleanup_dropin_after_revoke(
            read_freeze_document(self.authority), authority_root=self.authority,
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
