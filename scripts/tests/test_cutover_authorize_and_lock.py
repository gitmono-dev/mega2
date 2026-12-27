"""Wave 5D Part 2: DL-36 authorize-cutover receipt, durability and cross-root lock."""
import datetime
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parents[1]
_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_SCRIPTS))
from deploy_local.py import backup_restore as br
from deploy_local.py import ed25519_stdlib as ed25519
from deploy_local.py import manifest as mf
from deploy_local.py import migrator as mg
from deploy_local.py import updater as upd

SCRIPT = _ROOT / "deploy-local.sh"
SEED = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
SNAPSHOT = hashlib.sha256(b"snapshot").hexdigest()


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


def write_cold_proof(root, *, freeze_seq=2, tx_id="freeze-tx-1", project="mega2"):
    manifest = {
        "external_pg": {"lock_state": pg_lock_state()},
        "mount_groups": {"data": {"mount": "/srv/mega2"}},
        "binds": [],
        "ports": {},
    }
    document = mg.build_pre_freeze_state(
        tx_id=tx_id, project=project, freeze_seq=freeze_seq,
        services=freeze_services(), freeze_manifest=manifest,
    )
    document["stage"] = "stage2"
    document["stage2"] = {"complete": True, "detail": {"redis": True, "rustfs": True}}
    mg.write_pre_freeze_state(root, document)
    proof = {
        "schema": mg.STORAGE_FENCE_SCHEMA,
        "tx_id": tx_id,
        "unit": "mega2-data.mount",
        "live_options": "ro",
        "stage2": document["stage2"],
        "frozen": True,
        "storage_fence_verified": True,
        "pg_controldata": True,
        "tree_digest": mg.freeze_tree_digest(document),
        "issued_at": "2026-12-17T00:00:00Z",
    }
    path = Path(root) / mg.STORAGE_FENCE_VERIFIED_NAME
    path.write_text(json.dumps(proof, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)
    smaps = (
        "7f0000000000-7f0000001000 r--p 00000000 00:00 0 /srv/mega2/PG_VERSION\n"
        "VmFlags: rd mr mw me\n"
    )
    # The fixture mapping is read-only: rd mr me, with no mw token.
    smaps = smaps.replace(" rd mr mw me", " rd mr me")
    (Path(root) / mg.SOURCE_SMAPS_NAME).write_text(smaps, encoding="utf-8")
    os.chmod(Path(root) / mg.SOURCE_SMAPS_NAME, 0o600)
    lsof = "p42\nftxt\nn/usr/lib/dyld\n"
    (Path(root) / mg.DARWIN_LSOF_NAME).write_text(lsof, encoding="utf-8")
    os.chmod(Path(root) / mg.DARWIN_LSOF_NAME, 0o600)
    return document


def write_frozen_manifest(root, *, deployment_id="dep-0001", generation=4, freeze_seq=2,
                          challenge_state="cutover-frozen", project="mega2"):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    document = mf.new_manifest(
        deployment_id, project, str(root), generation=generation, challenge_state=challenge_state,
    )
    document["freeze_seq"] = int(freeze_seq)
    document["freeze_intent"] = {"tx_id": "freeze-tx-1", "freeze_seq": int(freeze_seq), "at": "2026-12-17T00:00:00Z"}
    path = mf.manifest_path(root)
    mf.sync_manifest_durable(path, document)
    return path


def payload_fields(**overrides):
    issued = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    expires = issued + datetime.timedelta(hours=1)
    fields = {
        "source_deployment_id": "dep-0001",
        "source_generation": 4,
        "grant_tx_id": "grant-tx-1",
        "target_id": "target-001",
        "target_challenge": "challenge-abc",
        "revoke_commit": hashlib.sha256(b"revoke:target-001:challenge-abc:s3cret").hexdigest(),
        "freeze_seq": 2,
        "final_snapshot_sha256": SNAPSHOT,
        "issued_at_utc": issued.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "expires_at_utc": expires.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    fields.update(overrides)
    return fields


def cutover_bundle(**overrides):
    bundle = {"bundle_kind": "cutover", "final_snapshot_sha256": SNAPSHOT}
    bundle.update(overrides)
    return bundle


def install_grant_key(authority_root):
    mg.write_grant_key_file(mg.grant_key_path(authority_root), SEED)
    return SEED


def disk_snapshot(root):
    state = {}
    for path in sorted(Path(root).rglob("*")):
        if path.is_file() and not path.is_symlink():
            state[str(path.relative_to(root))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return state


class MissingAnchorDocker:
    def run(self, *args):
        return 1, "", "No such object"


class AnchorDocker:
    def __init__(self, root, deployment_id="dep-0001", project="mega2"):
        self.root = str(root)
        self.deployment_id = deployment_id
        self.project = project

    def run(self, *args):
        if args and args[0] == "inspect" and len(args) > 1 and args[1] == "mega2-auth-" + self.project:
            labels = {
                "com.mega2.deployment_id": self.deployment_id,
                "com.mega2.authority_root": self.root,
                "com.mega2.project": self.project,
                "com.mega2.authority_schema": "1",
            }
            payload = [{
                "Config": {"Labels": labels},
                "State": {"Running": True},
                "Mounts": [{"Type": "volume", "Name": "mega2-auth-" + self.project, "RW": False}],
            }]
            return 0, json.dumps(payload), ""
        if len(args) >= 2 and args[0] == "volume" and args[1] == "inspect":
            labels = {
                "com.mega2.deployment_id": self.deployment_id,
                "com.mega2.authority_root": self.root,
                "com.mega2.project": self.project,
                "com.mega2.authority_schema": "1",
            }
            return 0, json.dumps([{"Labels": labels}]), ""
        return 1, "", "No such object"


class D36AuthorizeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        os.chmod(self.root, 0o700)
        self.authority = self.root / "authority"
        self.manifest = write_frozen_manifest(self.authority)
        write_cold_proof(self.authority)
        self.fields = payload_fields()
        self.lock_env = {
            "HOME": str(self.root / "home"),
            "MEGA2_DEPLOY_DIR": str(self.root / "deploy"),
            "XDG_CONFIG_HOME": str(self.root / "xdg"),
        }

    def tearDown(self):
        self.tmp.cleanup()

    def authorize(self, **overrides):
        arguments = {
            "manifest_path": self.manifest,
            "authority_root": self.authority,
            "tx_id": "grant-tx-1",
            "payload_fields": dict(self.fields),
            "bundle": cutover_bundle(),
            "lock_env": self.lock_env,
        }
        arguments.setdefault("docker", AnchorDocker(self.authority))
        arguments.setdefault("cold_proof", lambda _state, _document: {
            "proven": True, "freeze_seq": 2, "pg": True, "redis": True, "rustfs": True, "mounts": True,
        })
        arguments.update(overrides)
        return mg.authorize_cutover(**arguments)

    def test_dl36_read_only_authority_inspection_writes_nothing(self):
        before = disk_snapshot(self.authority)
        info = mf.inspect_local_write_authority(
            self.manifest, "migrate_authorize_cutover", read_only=True, authority_root=self.authority,
        )
        self.assertTrue(info["allowed"])
        self.assertTrue(info["read_only"])
        self.assertEqual(info["op"], "migrate_authorize_cutover")
        self.assertEqual(disk_snapshot(self.authority), before)
        clean_root = self.root / "clean-root"
        clean = write_frozen_manifest(clean_root, challenge_state="clean")
        refused = mf.inspect_local_write_authority(
            clean, "migrate_authorize_cutover", read_only=True, authority_root=clean_root,
        )
        self.assertFalse(refused["allowed"])
        self.assertEqual(refused["error"]["code"], "AUTHORITY_STATE_BLOCKED")
        with self.assertRaises(mf.AuthorityError) as caught:
            mf.inspect_local_write_authority(self.manifest, "migrate_authorize_cutover", read_only=False)
        self.assertEqual(caught.exception.code, "READ_ONLY_REQUIRED")
        with self.assertRaises(mf.AuthorityError):
            mf.validate_manifest({
                "manifest_version": 1,
                "deployment_id": "d",
                "project": "mega2",
                "challenge_state": "clean",
            })

    def test_dl36_authorize_refuses_non_frozen_and_missing_anchors(self):
        install_grant_key(self.authority)
        clean_root = self.root / "clean-auth"
        clean = write_frozen_manifest(clean_root, challenge_state="clean")
        write_cold_proof(clean_root)
        install_grant_key(clean_root)
        with self.assertRaises(mg.MigrateError) as caught:
            self.authorize(manifest_path=clean, authority_root=clean_root)
        self.assertEqual(caught.exception.code, "AUTHORITY_STATE_BLOCKED")
        self.assertEqual(mf.load_manifest(clean)["challenge_state"], "clean")
        self.assertFalse(mg.grant_receipt_path(clean_root).exists())
        with self.assertRaises(mg.MigrateError) as anchors:
            self.authorize(docker=MissingAnchorDocker())
        self.assertEqual(anchors.exception.code, "AUTHORITY_CONFLICT")
        self.assertEqual(mf.load_manifest(self.manifest)["challenge_state"], "cutover-frozen")
        self.assertFalse(mg.grant_receipt_path(self.authority).exists())

    def test_dl36_authorize_refuses_drill_bundle(self):
        install_grant_key(self.authority)
        with self.assertRaises(mg.MigrateError) as caught:
            self.authorize(bundle={"bundle_kind": "drill", "final_snapshot_sha256": SNAPSHOT})
        self.assertEqual(caught.exception.code, "GRANT_BUNDLE_KIND")
        self.assertFalse(mg.grant_receipt_path(self.authority).exists())
        self.assertEqual(mf.load_manifest(self.manifest)["challenge_state"], "cutover-frozen")

    def test_dl36_authorize_binds_manifest_bundle_and_cold_proof(self):
        install_grant_key(self.authority)
        cases = (
            {"payload_fields": dict(self.fields, source_deployment_id="OTHER"), "code": "GRANT_SOURCE_MISMATCH"},
            {"payload_fields": dict(self.fields, source_generation=99), "code": "GRANT_SOURCE_MISMATCH"},
            {"payload_fields": dict(self.fields, freeze_seq=77), "code": "GRANT_SOURCE_MISMATCH"},
            {"bundle": cutover_bundle(final_snapshot_sha256="b" * 64), "code": "GRANT_SNAPSHOT_MISMATCH"},
            {"payload_fields": dict(self.fields, final_snapshot_sha256="c" * 64), "code": "GRANT_SNAPSHOT_MISMATCH"},
        )
        for case in cases:
            with self.assertRaises(mg.MigrateError) as caught:
                self.authorize(**{key: value for key, value in case.items() if key != "code"})
            self.assertEqual(caught.exception.code, case["code"])
            self.assertEqual(mf.load_manifest(self.manifest)["challenge_state"], "cutover-frozen")
            self.assertIsNone(mf.load_manifest(self.manifest).get("active_grant"))
        fence = self.authority / mg.STORAGE_FENCE_VERIFIED_NAME
        fence.unlink()
        with self.assertRaises(mg.MigrateError) as cold:
            self.authorize()
        self.assertEqual(cold.exception.code, "GRANT_COLD_PROOF_REQUIRED")
        self.assertFalse(mg.grant_receipt_path(self.authority).exists())

    def test_dl36_missing_key_is_found_before_commit(self):
        with self.assertRaises(mg.MigrateError) as caught:
            self.authorize()
        self.assertEqual(caught.exception.code, "GRANT_KEY_MISSING")
        on_disk = mf.load_manifest(self.manifest)
        self.assertEqual(on_disk["challenge_state"], "cutover-frozen")
        self.assertIsNone(on_disk.get("active_grant"))
        self.assertFalse(mg.grant_receipt_path(self.authority).exists())

    def test_dl36_authorize_commits_active_grant_before_signing(self):
        install_grant_key(self.authority)
        observed = {}

        def signer(seed, message):
            on_disk = mf.load_manifest(self.manifest)
            observed["challenge_state"] = on_disk["challenge_state"]
            observed["active_grant"] = on_disk["active_grant"]
            observed["message"] = message
            return ed25519.sign(seed, message)

        result = self.authorize(sign_fn=signer)
        self.assertFalse(result["idempotent"])
        self.assertEqual(observed["challenge_state"], "migrated-out")
        self.assertEqual(observed["active_grant"]["grant_tx_id"], "grant-tx-1")
        self.assertEqual(observed["active_grant"]["revoke_commit"], self.fields["revoke_commit"])
        self.assertTrue(observed["message"].startswith(mg.GRANT_SIGNING_DOMAIN))
        on_disk = mf.load_manifest(self.manifest)
        self.assertEqual(on_disk["challenge_state"], "migrated-out")
        self.assertEqual(on_disk["active_grant"]["freeze_seq"], 2)
        self.assertEqual(mg.read_grant_receipt(self.authority)["signature_hex"], result["receipt"]["signature_hex"])
        self.assertEqual(stat.S_IMODE(mg.grant_receipt_path(self.authority).stat().st_mode), 0o600)

    def test_dl36_sync_failures_keep_freeze_and_sign_nothing(self):
        install_grant_key(self.authority)
        signed = []

        def signer(seed, message):
            signed.append(message)
            return ed25519.sign(seed, message)

        def failing_dir_sync(_directory):
            raise OSError("simulated directory fsync failure")

        with self.assertRaises(mf.AuthorityError) as directory:
            self.authorize(sign_fn=signer, dir_sync=failing_dir_sync)
        self.assertEqual(directory.exception.code, "MANIFEST_DIR_SYNC_PENDING")
        self.assertEqual(signed, [])
        self.assertEqual(mf.load_manifest(self.manifest)["challenge_state"], "cutover-frozen")
        self.assertFalse(mg.grant_receipt_path(self.authority).exists())

        original_full = mf._full_fsync

        def failing_full(_fd):
            raise OSError("simulated file fsync failure")

        mf._full_fsync = failing_full
        try:
            with self.assertRaises(OSError):
                self.authorize(sign_fn=signer)
        finally:
            mf._full_fsync = original_full
        self.assertEqual(signed, [])
        self.assertEqual(mf.load_manifest(self.manifest)["challenge_state"], "cutover-frozen")
        self.assertFalse(mg.grant_receipt_path(self.authority).exists())

        if hasattr(mf.fcntl, "F_FULLFSYNC"):
            original_fcntl = mf.fcntl.fcntl

            def failing_fullfsync(fd, cmd, *args):
                if cmd == mf.fcntl.F_FULLFSYNC:
                    raise OSError("simulated F_FULLFSYNC failure")
                return original_fcntl(fd, cmd, *args)

            mf.fcntl.fcntl = failing_fullfsync
            try:
                with self.assertRaises(OSError):
                    self.authorize(sign_fn=signer)
            finally:
                mf.fcntl.fcntl = original_fcntl
            self.assertEqual(signed, [])
            self.assertEqual(mf.load_manifest(self.manifest)["challenge_state"], "cutover-frozen")
            self.assertIsNone(mf.load_manifest(self.manifest).get("active_grant"))
            self.assertFalse(mg.grant_receipt_path(self.authority).exists())

    def test_dl36_ten_field_canonical_receipt_is_idempotent(self):
        install_grant_key(self.authority)
        fields = dict(self.fields)
        first = self.authorize(payload_fields=fields)
        receipt = first["receipt"]
        for name in mg.GRANT_FIELDS:
            self.assertIn(name, receipt)
        self.assertEqual(len(mg.GRANT_FIELDS), 10)
        self.assertIn("expires_at_utc", receipt)
        canonical = mg.grant_canonical_bytes(receipt)
        self.assertEqual(
            canonical,
            json.dumps({key: fields[key] for key in mg.GRANT_FIELDS},
                       sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8"),
        )
        self.assertTrue(mg.verify_grant_receipt(receipt, authority_root=self.authority))
        tampered = dict(receipt)
        tampered["expires_at_utc"] = "2030-01-01T00:00:00Z"
        with self.assertRaises(mg.MigrateError) as caught:
            mg.verify_grant_receipt(tampered, authority_root=self.authority)
        self.assertEqual(caught.exception.code, "GRANT_RECEIPT_SIGNATURE")
        second = self.authorize(payload_fields=dict(self.fields))
        self.assertTrue(second["idempotent"])
        self.assertEqual(second["receipt"]["signature_hex"], receipt["signature_hex"])
        self.assertEqual(second["receipt"]["expires_at_utc"], fields["expires_at_utc"])

    def test_dl36_receipt_reuse_checks_manifest_signature_and_expiry(self):
        install_grant_key(self.authority)
        first = self.authorize()
        receipt_path = mg.grant_receipt_path(self.authority)
        document = mf.load_manifest(self.manifest)
        document["active_grant"]["revoke_commit"] = hashlib.sha256(b"other-commit").hexdigest()
        mf.sync_manifest_durable(self.manifest, document)
        with self.assertRaises(mg.MigrateError) as conflict:
            self.authorize()
        self.assertEqual(conflict.exception.code, "GRANT_CONFLICT")

        document = mf.load_manifest(self.manifest)
        document["active_grant"]["revoke_commit"] = first["receipt"]["revoke_commit"]
        mf.sync_manifest_durable(self.manifest, document)
        bad = dict(first["receipt"])
        bad["signature_hex"] = "00" * 64
        receipt_path.write_text(json.dumps(bad, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.chmod(receipt_path, 0o600)
        before = mf.load_manifest(self.manifest)
        with self.assertRaises(mg.MigrateError) as signature:
            self.authorize()
        self.assertEqual(signature.exception.code, "GRANT_RECEIPT_SIGNATURE")
        self.assertEqual(mf.load_manifest(self.manifest)["active_grant"]["revoke_commit"], before["active_grant"]["revoke_commit"])

        receipt_path.write_text(json.dumps(first["receipt"], indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.chmod(receipt_path, 0o600)
        expires = mg._parse_grant_timestamp(first["receipt"]["expires_at_utc"], "expires_at_utc")
        with self.assertRaises(mg.MigrateError) as expired:
            self.authorize(now=expires + datetime.timedelta(seconds=1))
        self.assertEqual(expired.exception.code, "GRANT_EXPIRED")
        self.assertEqual(mg.read_grant_receipt(self.authority)["expires_at_utc"], first["receipt"]["expires_at_utc"])

    def test_dl36_crash_retry_reuses_recorded_timestamps(self):
        install_grant_key(self.authority)

        def exploding(_seed, _message):
            raise RuntimeError("signer crashed after commit")

        omitted = dict(self.fields)
        omitted.pop("issued_at_utc")
        omitted.pop("expires_at_utc")
        with self.assertRaises(RuntimeError):
            self.authorize(payload_fields=omitted, sign_fn=exploding)
        recorded = mf.load_manifest(self.manifest)
        self.assertEqual(recorded["challenge_state"], "migrated-out")
        self.assertFalse(mg.grant_receipt_path(self.authority).exists())
        issued = recorded["active_grant"]["issued_at_utc"]
        expires = recorded["active_grant"]["expires_at_utc"]
        retried = self.authorize(payload_fields=omitted)
        self.assertEqual(retried["receipt"]["issued_at_utc"], issued)
        self.assertEqual(retried["receipt"]["expires_at_utc"], expires)
        self.assertEqual(mf.load_manifest(self.manifest)["active_grant"]["issued_at_utc"], issued)

    def test_dl36_conflicting_revoke_commit_raises_grant_conflict(self):
        install_grant_key(self.authority)
        self.authorize()
        conflict_fields = dict(self.fields, revoke_commit=hashlib.sha256(b"different-commit").hexdigest())
        with self.assertRaises(mg.MigrateError) as caught:
            self.authorize(payload_fields=conflict_fields)
        self.assertEqual(caught.exception.code, "GRANT_CONFLICT")
        self.assertEqual(
            mf.load_manifest(self.manifest)["active_grant"]["revoke_commit"],
            self.fields["revoke_commit"],
        )

    def test_dl36_concurrent_issuers_publish_one_receipt(self):
        install_grant_key(self.authority)
        outcomes = []

        def worker(commit):
            for _attempt in range(40):
                try:
                    result = self.authorize(payload_fields=dict(self.fields, revoke_commit=commit))
                    outcomes.append(("ok", result["receipt"]["revoke_commit"]))
                    return
                except upd.LockError as exc:
                    if exc.code != "AUTHORITY_LOCK_BUSY":
                        outcomes.append(("err", exc.code))
                        return
                    threading.Event().wait(0.05)
                except mg.MigrateError as exc:
                    outcomes.append(("err", exc.code))
                    return
            outcomes.append(("err", "AUTHORITY_LOCK_BUSY"))

        first = self.fields["revoke_commit"]
        second = hashlib.sha256(b"racer-commit").hexdigest()
        threads = [threading.Thread(target=worker, args=(first,)), threading.Thread(target=worker, args=(second,))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        winners = [item for item in outcomes if item[0] == "ok"]
        self.assertEqual(len(winners), 1)
        receipt = mg.read_grant_receipt(self.authority)
        self.assertEqual(receipt["revoke_commit"], winners[0][1])
        self.assertEqual(mf.load_manifest(self.manifest)["active_grant"]["revoke_commit"], winners[0][1])
        loser = second if winners[0][1] == first else first
        with self.assertRaises(mg.MigrateError) as caught:
            self.authorize(payload_fields=dict(self.fields, revoke_commit=loser))
        self.assertEqual(caught.exception.code, "GRANT_CONFLICT")

    def test_dl36_active_grant_locks_ordinary_writes_across_state_roots(self):
        home = Path(self.lock_env["HOME"])
        grant_root = home / ".mega2" / "secrets" / "mega2"
        self.manifest = write_frozen_manifest(grant_root)
        self.authority = grant_root
        write_cold_proof(grant_root)
        install_grant_key(grant_root)
        self.authorize(manifest_path=self.manifest, authority_root=grant_root)
        for op in ("deploy", "start", "rebuild", "backup", "restore", "update", "migrate_export"):
            info = mf.inspect_local_write_authority(
                self.manifest, op, read_only=True, authority_root=grant_root,
            )
            self.assertFalse(info["allowed"], op)
            self.assertIn(info["error"]["code"], ("AUTHORITY_STATE_BLOCKED", "RESIDUAL_FENCE_STATE", "WRITE_AUTHORITY_FENCED"))
        saved_freeze = (grant_root / mg.FREEZE_STATE_NAME).read_bytes()
        saved_fence = (grant_root / mg.STORAGE_FENCE_VERIFIED_NAME).read_bytes()
        (grant_root / mg.FREEZE_STATE_NAME).unlink()
        (grant_root / mg.STORAGE_FENCE_VERIFIED_NAME).unlink()
        try:
            locked = mf.inspect_local_write_authority(
                self.manifest, "deploy", read_only=True, authority_root=grant_root,
            )
            self.assertFalse(locked["allowed"])
            self.assertEqual(locked["error"]["code"], "AUTHORITY_STATE_BLOCKED")
        finally:
            (grant_root / mg.FREEZE_STATE_NAME).write_bytes(saved_freeze)
            os.chmod(grant_root / mg.FREEZE_STATE_NAME, 0o600)
            (grant_root / mg.STORAGE_FENCE_VERIFIED_NAME).write_bytes(saved_fence)
            os.chmod(grant_root / mg.STORAGE_FENCE_VERIFIED_NAME, 0o600)
        other = Path(self.lock_env["MEGA2_DEPLOY_DIR"]) / "secrets" / "mega2"
        other_manifest = write_frozen_manifest(other, challenge_state="clean", deployment_id="dep-other")
        previous = {key: os.environ.get(key) for key in self.lock_env}
        os.environ.update(self.lock_env)
        try:
            foreign = mf.inspect_local_write_authority(
                other_manifest, "deploy", read_only=True, authority_root=other,
            )
            self.assertFalse(foreign["allowed"])
            self.assertEqual(foreign["error"]["code"], "AUTHORITY_STATE_BLOCKED")
            with self.assertRaises(br.BackupError) as backup:
                br.preflight_gate(other_manifest, other)
            self.assertEqual(backup.exception.code, "AUTHORITY_STATE_BLOCKED")
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        cold_restart = json.loads(self.manifest.read_text(encoding="utf-8"))
        self.assertEqual(cold_restart["active_grant"]["target_id"], "target-001")
        locks = upd.lock_all_state_roots("mega2", env=self.lock_env, token="token-1")
        self.assertGreaterEqual(len(locks["handles"]), 3)
        for root in locks["roots"]:
            self.assertTrue((Path(root) / "mega2-lock-mega2.lock").exists())
            self.assertTrue((Path(root) / "mega2-auth-mega2.lock").exists())
        with self.assertRaises(upd.LockError) as busy:
            upd.lock_all_state_roots("mega2", env=self.lock_env, token="token-2")
        self.assertEqual(busy.exception.code, "AUTHORITY_LOCK_BUSY")
        self.assertEqual(upd.release_all_state_roots(locks)["released"].count("mega2-lock-mega2.lock"), len(locks["roots"]))

    def test_dl36_lock_cleanup_after_fsync_failure(self):
        root = self.root / "lock-root"
        root.mkdir()
        original = os.fsync
        calls = {"n": 0}

        def boom(fd):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("simulated lock fsync failure")
            return original(fd)

        os.fsync = boom
        try:
            with self.assertRaises(OSError):
                upd.acquire_dual_lock("mega2", authority_root=root, token="token-a")
        finally:
            os.fsync = original
        handle = upd.acquire_dual_lock("mega2", authority_root=root, token="token-b")
        self.assertEqual(len(handle["locks"]), 2)
        self.assertEqual(upd.release_dual_lock(handle)["released"], ["mega2-auth-mega2.lock", "mega2-lock-mega2.lock"])

    def test_dl36_authorize_cutover_cli_stays_gated(self):
        out = io.StringIO()
        err = io.StringIO()
        code = mg.migrate_cli(["authorize-cutover"], out=out, err=err)
        self.assertEqual(code, 2)
        self.assertIn("MIGRATE_CUTOVER_NOT_YET_ENABLED", err.getvalue())
        self.assertNotIn("show-grant-pubkey", err.getvalue())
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
            [str(SCRIPT), "--non-interactive", "migrate", "authorize-cutover"],
            env=env, capture_output=True, text=True,
        )
        self.assertNotEqual(ran.returncode, 0)
        self.assertIn("MIGRATE_CUTOVER_NOT_YET_ENABLED", ran.stdout + ran.stderr)
        self.assertTrue(callable(mg.show_grant_pubkey))


class D146GrantKeyAndProofTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        os.chmod(self.root, 0o700)
        self.authority = self.root / "authority"
        self.manifest = write_frozen_manifest(self.authority)
        write_cold_proof(self.authority)
        self.fields = payload_fields()
        self.lock_env = {
            "HOME": str(self.root / "home"),
            "MEGA2_DEPLOY_DIR": str(self.root / "deploy"),
            "XDG_CONFIG_HOME": str(self.root / "xdg"),
        }

    def tearDown(self):
        self.tmp.cleanup()

    def authorize(self, **overrides):
        arguments = {
            "manifest_path": self.manifest,
            "authority_root": self.authority,
            "tx_id": "grant-tx-1",
            "payload_fields": dict(self.fields),
            "bundle": cutover_bundle(),
            "lock_env": self.lock_env,
        }
        arguments.setdefault("docker", AnchorDocker(self.authority))
        arguments.setdefault("cold_proof", lambda _state, _document: {
            "proven": True, "freeze_seq": 2, "pg": True, "redis": True, "rustfs": True, "mounts": True,
        })
        arguments.update(overrides)
        return mg.authorize_cutover(**arguments)

    def test_dl146_dry_run_show_grant_pubkey_writes_nothing(self):
        before = disk_snapshot(self.root)
        result = mg.show_grant_pubkey(authority_root=self.authority, dry_run=True, env=self.lock_env)
        self.assertTrue(result["dry_run"])
        self.assertFalse(result["created"])
        self.assertEqual(result["code"], mg.SHOW_GRANT_PUBKEY_DRY_RUN)
        self.assertFalse(mg.grant_key_path(self.authority).exists())
        self.assertEqual(disk_snapshot(self.root), before)
        self.assertFalse((Path(self.lock_env["HOME"]) / ".mega2").exists())

    def test_dl146_show_grant_pubkey_creates_0600_key_with_o_excl(self):
        seen = []
        synced = []
        real_open = os.open
        real_fsync = os.fsync

        def tracking_open(path, flags, mode=0o777):
            seen.append(flags)
            return real_open(path, flags, mode)

        def tracking_fsync(fd):
            synced.append(fd)
            return real_fsync(fd)

        result = mg.show_grant_pubkey(
            authority_root=self.authority, env=self.lock_env,
            open_fn=tracking_open, fsync_fn=tracking_fsync,
        )
        self.assertTrue(result["created"])
        self.assertEqual(result["mode"], 0o600)
        self.assertEqual(stat.S_IMODE(mg.grant_key_path(self.authority).stat().st_mode), 0o600)
        self.assertTrue(any(flags & os.O_EXCL and flags & os.O_CREAT for flags in seen))
        self.assertTrue(synced)
        lock_names = sorted(
            path.name for path in Path(self.lock_env["MEGA2_DEPLOY_DIR"]).rglob("*.lock")
        )
        self.assertIn("mega2-lock-mega2.lock", lock_names)
        self.assertIn("mega2-auth-mega2.lock", lock_names)
        self.assertTrue(result["source_grant_pubkey_pem"].startswith("-----BEGIN PUBLIC KEY-----"))

    def test_dl146_show_grant_pubkey_never_overwrites_existing_key(self):
        install_grant_key(self.authority)
        before = mg.grant_key_path(self.authority).read_bytes()
        result = mg.show_grant_pubkey(authority_root=self.authority, env=self.lock_env)
        self.assertFalse(result["created"])
        self.assertEqual(mg.grant_key_path(self.authority).read_bytes(), before)

        def conflicting_link(src, dst):
            Path(dst).write_bytes(before)
            os.chmod(dst, 0o600)
            raise FileExistsError(dst)

        mg.grant_key_path(self.authority).unlink()
        raced = mg.show_grant_pubkey(authority_root=self.authority, env=self.lock_env, link_fn=conflicting_link)
        self.assertFalse(raced["created"])
        self.assertEqual(mg.grant_key_path(self.authority).read_bytes(), before)
        leftovers = [path.name for path in self.authority.iterdir() if path.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_dl146_short_key_write_publishes_nothing_and_retry_succeeds(self):
        def stalled_write(_fd, _data):
            return 0

        with self.assertRaises(mg.MigrateError) as caught:
            mg.show_grant_pubkey(authority_root=self.authority, env=self.lock_env, write_fn=stalled_write)
        self.assertEqual(caught.exception.code, "GRANT_KEY_WRITE_SHORT")
        self.assertFalse(mg.grant_key_path(self.authority).exists())
        self.assertEqual([path.name for path in self.authority.iterdir() if path.name.endswith(".tmp")], [])

        def partial_write(fd, data):
            return os.write(fd, bytes(data[:1]))

        partial = mg.show_grant_pubkey(authority_root=self.authority, env=self.lock_env, write_fn=partial_write)
        self.assertTrue(partial["created"])
        self.assertEqual(len(mg.grant_key_path(self.authority).read_bytes()), 65)
        mg.grant_key_path(self.authority).unlink()

        def failing_fsync(_fd):
            raise OSError("simulated key fsync failure")

        with self.assertRaises(OSError):
            mg.show_grant_pubkey(authority_root=self.authority, env=self.lock_env, fsync_fn=failing_fsync)
        self.assertFalse(mg.grant_key_path(self.authority).exists())
        self.assertEqual([path.name for path in self.authority.iterdir() if path.name.endswith(".tmp")], [])
        created = mg.show_grant_pubkey(authority_root=self.authority, env=self.lock_env)
        self.assertTrue(created["created"])
        self.assertEqual(created["mode"], 0o600)

    def test_dl146_show_grant_pubkey_cli_dry_run_and_create(self):
        deploy = Path(self.lock_env["MEGA2_DEPLOY_DIR"])
        root = deploy / "secrets" / "mega2"
        root.mkdir(parents=True)
        os.chmod(root, 0o700)
        previous = {key: os.environ.get(key) for key in ("HOME", "MEGA2_DEPLOY_DIR", "XDG_CONFIG_HOME")}
        os.environ.update(self.lock_env)
        try:
            out = io.StringIO()
            err = io.StringIO()
            code = mg.migrate_cli(["show-grant-pubkey", "--dry-run"], out=out, err=err)
            self.assertEqual(code, 0)
            self.assertIn(mg.SHOW_GRANT_PUBKEY_DRY_RUN, out.getvalue())
            self.assertFalse(mg.grant_key_path(root).exists())
            out = io.StringIO()
            code = mg.migrate_cli(["show-grant-pubkey"], out=out, err=err)
            self.assertEqual(code, 0)
            self.assertTrue(mg.grant_key_path(root).is_file())
            self.assertEqual(stat.S_IMODE(mg.grant_key_path(root).stat().st_mode), 0o600)
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    def test_dl146_missing_or_failed_proof_signs_no_receipt(self):
        install_grant_key(self.authority)
        signed = []

        def signer(seed, message):
            signed.append(message)
            return ed25519.sign(seed, message)

        fence = self.authority / mg.STORAGE_FENCE_VERIFIED_NAME
        document = json.loads(fence.read_text(encoding="utf-8"))
        document["pg_controldata"] = False
        fence.write_text(json.dumps(document), encoding="utf-8")
        os.chmod(fence, 0o600)
        with self.assertRaises(mg.MigrateError) as failed:
            self.authorize(sign_fn=signer)
        self.assertEqual(failed.exception.code, "GRANT_PRECONDITION_FAILED")
        (self.authority / mg.DARWIN_LSOF_NAME).unlink()
        with self.assertRaises(mg.MigrateError) as missing:
            self.authorize(sign_fn=signer)
        self.assertIn(missing.exception.code, ("GRANT_PRECONDITION_MISSING", "GRANT_PRECONDITION_FAILED", "GRANT_COLD_PROOF_REQUIRED"))
        self.assertEqual(signed, [])
        self.assertEqual(mf.load_manifest(self.manifest)["challenge_state"], "cutover-frozen")
        self.assertFalse(mg.grant_receipt_path(self.authority).exists())

    def test_dl146_source_smaps_vmflags_mw_is_refused(self):
        install_grant_key(self.authority)
        writable = (
            "7f0000000000-7f0000001000 rw-p 00000000 00:00 0 /srv/mega2/PG_VERSION\n"
            "VmFlags: rd wr mr mw me\n"
        )
        with self.assertRaises(mg.MigrateError) as caught:
            self.authorize(smaps_text=writable)
        self.assertEqual(caught.exception.code, "SOURCE_WRITABLE_MAPPING")
        with self.assertRaises(mg.MigrateError) as empty:
            mg.assert_source_smaps_read_only("", ["/srv/mega2"])
        self.assertEqual(empty.exception.code, "SOURCE_SMAPS_UNPROVEN")
        with self.assertRaises(mg.MigrateError) as bare:
            mg.assert_source_smaps_read_only(
                "7f0000000000-7f0000001000 rw-s 00000000 00:00 0 /srv/mega2/PG_VERSION\n",
                ["/srv/mega2"],
            )
        self.assertEqual(bare.exception.code, "SOURCE_SMAPS_UNPROVEN")
        unrelated = (
            "7f0000000000-7f0000001000 r-xp 00000000 00:00 0 /bin/tool\n"
            "VmFlags: rd ex mr mw me\n"
            "7f0000002000-7f0000003000 r--p 00000000 00:00 0 /srv/mega2/PG_VERSION\n"
            "VmFlags: rd mr me\n"
        )
        proved = mg.assert_source_smaps_read_only(unrelated, ["/srv/mega2"])
        self.assertEqual(proved["writable"], 0)
        self.assertFalse(mg.grant_receipt_path(self.authority).exists())
        self.assertEqual(mf.load_manifest(self.manifest)["challenge_state"], "cutover-frozen")

    def test_dl146_darwin_lsof_ftxt_mapping_must_be_captured(self):
        install_grant_key(self.authority)
        foreign = "p1\nftxt\nn/usr/lib/dyld\nf5\nn/srv/mega2/PG_VERSION\n"
        self.assertEqual(mg.assert_darwin_lsof_ftxt(foreign, "/srv/mega2")["captured"], 0)
        split = "p1\nftxt\nn/bin/x\np2\nf3\nn/srv/mega2/PG_VERSION\n"
        self.assertEqual(mg.assert_darwin_lsof_ftxt(split, "/srv/mega2")["captured"], 0)
        with self.assertRaises(mg.MigrateError) as caught:
            mg.assert_darwin_lsof_ftxt("p1\nftxt\nn/srv/mega2/base/1\n", "/srv/mega2")
        self.assertEqual(caught.exception.code, "DARWIN_LSOF_FTXT_PRESENT")
        with self.assertRaises(mg.MigrateError) as empty_access:
            mg.assert_darwin_lsof_ftxt("p1\nftxt\na \ntREG\nn/srv/mega2/base/1\n", "/srv/mega2")
        self.assertEqual(empty_access.exception.code, "DARWIN_LSOF_FTXT_PRESENT")
        result = self.authorize(lsof_output=foreign)
        self.assertTrue(result["ok"])

    def test_dl146_external_fstab_never_overwritten_on_vi_or_eexist(self):
        fstab = self.root / "fstab"
        fstab.write_text("UUID=OLD /data ext4 rw 0 0\n", encoding="utf-8")
        original = fstab.read_bytes()

        def editor(fd):
            replacement = self.root / "fstab.vi"
            replacement.write_text("UUID=OLD /data ext4 rw 0 0\n/dev/vi /added ext4 rw 0 0\n", encoding="utf-8")
            os.replace(replacement, fstab)
            return mg.full_fsync(fd)

        with self.assertRaises(mg.MigrateError) as caught:
            mg.commit_fstab_once(
                str(fstab), "UUID=OLD /data ext4 ro 0 0\n",
                existed_before=True, created_by_mega2=False, fullfsync=editor,
            )
        self.assertEqual(caught.exception.code, "FSTAB_ENTRY_CONFLICT")
        self.assertIn(b"/dev/vi /added", fstab.read_bytes())
        self.assertNotEqual(fstab.read_bytes(), original)

        fresh = self.root / "fstab-new"
        real_link = os.link

        def racing_link(src, dst):
            Path(dst).write_text("external\n", encoding="utf-8")
            return real_link(src, dst)

        original_link = os.link
        os.link = racing_link
        try:
            with self.assertRaises(mg.MigrateError) as created:
                mg.commit_fstab_once(
                    str(fresh), "UUID=NEW /data ext4 ro 0 0\n",
                    existed_before=False, created_by_mega2=True,
                )
            self.assertEqual(created.exception.code, "FSTAB_CREATE_CONFLICT")
        finally:
            os.link = original_link
        self.assertEqual(fresh.read_text(encoding="utf-8"), "external\n")

        live = self.root / "fstab-live"
        live.write_text("UUID=OLD /data ext4 rw 0 0\n", encoding="utf-8")
        owned = [{"source": "UUID=OLD", "mount_point": "/data", "fs_type": "ext4", "options": "ro"}]

        class Host:
            def run(self, argv):
                return 0, "", ""

        original_render = mg.render_fstab

        def render_and_edit(entries, existing=(), **kwargs):
            live.write_text("UUID=OLD /data ext4 rw 0 0\n/dev/vi /added ext4 rw 0 0\n", encoding="utf-8")
            return original_render(entries, existing, **kwargs)

        mg.render_fstab = render_and_edit
        try:
            with self.assertRaises(mg.MigrateError) as live_caught:
                mg.stage1_linux_fstab(str(live), owned, host=Host())
            self.assertEqual(live_caught.exception.code, "FSTAB_ENTRY_CONFLICT")
        finally:
            mg.render_fstab = original_render
        self.assertIn("/dev/vi /added", live.read_text(encoding="utf-8"))

    def test_dl146_smaps_deleted_space_and_coverage_are_checked(self):
        deleted = (
            "7f0000000000-7f0000001000 rw-s 00000000 00:00 0 /srv/mega2/base/1 (deleted)\n"
            "VmFlags: rd wr sh mr mw me\n"
        )
        with self.assertRaises(mg.MigrateError) as caught:
            mg.assert_source_smaps_read_only(deleted, ["/srv/mega2"])
        self.assertEqual(caught.exception.code, "SOURCE_WRITABLE_MAPPING")
        spaced = (
            "7f0000000000-7f0000001000 rw-s 00000000 00:00 0 /srv/mega2/my file\n"
            "VmFlags: rd wr sh mr mw me\n"
        )
        with self.assertRaises(mg.MigrateError):
            mg.assert_source_smaps_read_only(spaced, ["/srv/mega2"])
        good = (
            "7f0000000000-7f0000001000 r--s 00000000 00:00 0 /srv/mega2/PG_VERSION\n"
            "VmFlags: rd mr me\n"
        )
        with self.assertRaises(mg.MigrateError) as missing:
            mg.assert_source_smaps_read_only(good, ["/srv/mega2", "/srv/other"])
        self.assertEqual(missing.exception.code, "SOURCE_SMAPS_UNPROVEN")

    def test_dl146_external_fstab_created_during_render_is_not_replaced(self):
        live = self.root / "fstab-created"
        owned = [{"source": "UUID=OLD", "mount_point": "/data", "fs_type": "ext4", "options": "ro"}]
        original = mg.render_fstab

        class Host:
            def run(self, argv):
                return 0, "", ""

        def render_and_edit(entries, existing=(), **kwargs):
            live.write_text("/dev/vi /added ext4 rw 0 0\n", encoding="utf-8")
            return original(entries, existing, **kwargs)

        mg.render_fstab = render_and_edit
        try:
            with self.assertRaises(mg.MigrateError) as caught:
                mg.stage1_linux_fstab(str(live), owned, host=Host())
            self.assertEqual(caught.exception.code, "FSTAB_CREATE_CONFLICT")
        finally:
            mg.render_fstab = original
        self.assertEqual(live.read_text(encoding="utf-8"), "/dev/vi /added ext4 rw 0 0\n")

    def test_dl146_temp_key_cleanup_is_owned_and_retry_reproves(self):
        root = self.root / "key-cleanup"
        sentinel = root / "sentinel"

        def failing_open(path, flags, mode):
            Path(path).write_bytes(b"other")
            raise FileExistsError

        with self.assertRaises(FileExistsError):
            mg.show_grant_pubkey(authority_root=root, open_fn=failing_open)
        self.assertFalse(sentinel.exists())
        install_grant_key(root)
        calls = []
        result = mg.show_grant_pubkey(authority_root=root, fsync_dir=lambda path: calls.append(str(path)))
        self.assertFalse(result["created"])
        self.assertTrue(calls)

    def test_dl146_each_missing_proof_has_a_distinct_refusal(self):
        install_grant_key(self.authority)
        fence = self.authority / mg.STORAGE_FENCE_VERIFIED_NAME
        for key, value in (("unit", None), ("live_options", "rw"), ("pg_controldata", False), ("tree_digest", "0" * 64)):
            document = json.loads(fence.read_text(encoding="utf-8"))
            document[key] = value
            fence.write_text(json.dumps(document), encoding="utf-8")
            os.chmod(fence, 0o600)
            with self.assertRaises(mg.MigrateError) as caught:
                self.authorize()
            self.assertEqual(caught.exception.code, "GRANT_PRECONDITION_FAILED")
            self.assertFalse(mg.grant_receipt_path(self.authority).exists())
            self.assertEqual(mf.load_manifest(self.manifest)["challenge_state"], "cutover-frozen")
            write_cold_proof(self.authority)

    def test_dl146_drill_import_and_revoke_receipt_cli_stay_gated(self):
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.root / "cli-home"),
            "TMPDIR": str(self.root / "cli-tmp"),
            "MEGA2_DEPLOY_DIR": str(self.root / "cli-deploy"),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        Path(env["HOME"]).mkdir()
        Path(env["TMPDIR"]).mkdir()
        drill = subprocess.run(
            [str(SCRIPT), "--non-interactive", "migrate", "import", "--intent=drill"],
            env=env, capture_output=True, text=True,
        )
        self.assertNotEqual(drill.returncode, 0)
        self.assertIn("MIGRATE_DRILL_NOT_YET_ENABLED", drill.stdout + drill.stderr)
        revoke = subprocess.run(
            [str(SCRIPT), "--non-interactive", "migrate", "unfreeze", "--revoke-receipt", "/nonexistent"],
            env=env, capture_output=True, text=True,
        )
        self.assertNotEqual(revoke.returncode, 0)
        self.assertIn("MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED", revoke.stdout + revoke.stderr)
        public = subprocess.run(
            [str(SCRIPT), "--non-interactive", "migrate", "show-grant-pubkey"],
            env=env, capture_output=True, text=True,
        )
        self.assertNotEqual(public.returncode, 0)
        self.assertIn("UNKNOWN_SUBCOMMAND", public.stdout + public.stderr)


if __name__ == "__main__":
    unittest.main()
