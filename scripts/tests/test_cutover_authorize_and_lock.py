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
        "issued_at": "2026-12-17T00:00:00Z",
    }
    path = Path(root) / mg.STORAGE_FENCE_VERIFIED_NAME
    path.write_text(json.dumps(proof, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)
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

    def test_dl36_cold_proof_is_mandatory_and_conflict_precedes_expiry(self):
        install_grant_key(self.authority)
        with self.assertRaises(mg.MigrateError) as caught:
            self.authorize(cold_proof=None)
        self.assertEqual(caught.exception.code, "GRANT_COLD_PROOF_REQUIRED")
        self.assertFalse(mg.grant_receipt_path(self.authority).exists())
        first = self.authorize()
        self.assertTrue(first["ok"])
        expiry = mg._parse_grant_timestamp(first["receipt"]["expires_at_utc"], "expires_at_utc")
        changed = dict(self.fields, revoke_commit=hashlib.sha256(b"different").hexdigest())
        with self.assertRaises(mg.MigrateError) as caught:
            self.authorize(payload_fields=changed, now=expiry)
        self.assertEqual(caught.exception.code, "GRANT_CONFLICT")
        advanced = dict(self.fields, expires_at_utc="2099-01-01T00:00:00Z")
        with self.assertRaises(mg.MigrateError) as caught:
            self.authorize(payload_fields=advanced)
        self.assertEqual(caught.exception.code, "GRANT_CONFLICT")

    def test_dl36_receipt_pending_is_reconciled_before_reuse(self):
        install_grant_key(self.authority)
        receipt = mg.grant_receipt_path(self.authority)
        original = mf.fsync_dir

        def fail_after_publication(directory):
            if receipt.exists():
                raise OSError("receipt directory sync failed")
            return original(directory)

        with self.assertRaises(OSError):
            self.authorize(dir_sync=fail_after_publication)
        self.assertTrue(receipt.exists())
        self.assertTrue(mg.grant_receipt_pending_path(self.authority).exists())
        with self.assertRaises(mg.MigrateError) as caught:
            mg.read_grant_receipt(self.authority)
        self.assertEqual(caught.exception.code, "GRANT_RECEIPT_PENDING")
        recovered = self.authorize()
        self.assertTrue(recovered["ok"])
        self.assertIsNotNone(mg.read_grant_receipt(self.authority))
        self.assertFalse(mg.grant_receipt_pending_path(self.authority).exists())

    def test_dl36_inconsistent_active_grant_state_is_refused(self):
        install_grant_key(self.authority)
        self.authorize()
        document = mf.load_manifest(self.manifest)
        document["challenge_state"] = "cutover-frozen"
        mf.sync_manifest_durable(self.manifest, document)
        with self.assertRaises(mg.MigrateError) as caught:
            self.authorize()
        self.assertEqual(caught.exception.code, "GRANT_STATE_CONFLICT")

    def test_dl36_direct_manifest_inspect_has_no_definition_order_error(self):
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.root / "inspect-home"),
            "TMPDIR": str(self.root / "inspect-tmp"),
            "MEGA2_DEPLOY_DIR": str(self.root / "inspect-deploy"),
            "XDG_CONFIG_HOME": str(self.root / "inspect-xdg"),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        Path(env["HOME"]).mkdir()
        Path(env["TMPDIR"]).mkdir()
        proc = subprocess.run(
            [sys.executable, "-I", "-B", str(_ROOT / "scripts/deploy_local/py/manifest.py"),
             "inspect", "--authority-root", str(self.authority), "--project", "mega2", "--op", "deploy"],
            cwd=str(_ROOT), env=env, capture_output=True, text=True, check=False,
        )
        self.assertNotIn("NameError", proc.stderr)
        self.assertNotIn("AttributeError", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertIn(proc.returncode, (0, 3))
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["op"], "deploy")
        self.assertTrue(payload["read_only"])
        self.assertIn("allowed", payload)
        self.assertEqual(payload["authority_root"], str(self.authority))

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
                br.preflight_gate(other_manifest, other, docker=AnchorDocker(grant_root))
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
        self.assertFalse(hasattr(mg, "show_grant_pubkey"))

    def test_dl36_authorize_retry_recovers_crash_before_receipt_replace(self):
        install_grant_key(self.authority)
        pending = mg.grant_receipt_pending_path(self.authority)
        pending.write_bytes(b"pending\n")
        os.chmod(pending, 0o600)
        leftover = self.authority / (".grant-receipt.%d.tmp" % os.getpid())
        leftover.write_bytes(b"partial")
        document = mf.load_manifest(self.manifest)
        document["challenge_state"] = "migrated-out"
        document["active_grant"] = dict(self.fields)
        document["active_grant"]["receipt_sha256"] = mg.grant_receipt_sha256(self.fields)
        document["active_grant"]["bundle_kind"] = "cutover"
        mf.sync_manifest_durable(self.manifest, document)
        self.assertFalse(mg.grant_receipt_path(self.authority).exists())
        recovered = self.authorize()
        self.assertTrue(recovered["ok"])
        self.assertEqual(recovered["receipt"]["revoke_commit"], self.fields["revoke_commit"])
        self.assertFalse(pending.exists())
        self.assertFalse(leftover.exists())
        self.assertIsNotNone(mg.read_grant_receipt(self.authority))

    def test_dl36_last_receipt_dir_sync_failure_stays_unreadable(self):
        install_grant_key(self.authority)
        receipt = mg.grant_receipt_path(self.authority)
        pending = mg.grant_receipt_pending_path(self.authority)
        original = mf.fsync_dir

        def fail_after_marker_unlink(directory):
            if receipt.exists() and not pending.exists():
                raise OSError("final receipt directory sync failed")
            return original(directory)

        with self.assertRaises(OSError):
            self.authorize(dir_sync=fail_after_marker_unlink)
        self.assertTrue(receipt.exists())
        self.assertTrue(pending.exists())
        with self.assertRaises(mg.MigrateError) as caught:
            mg.read_grant_receipt(self.authority)
        self.assertEqual(caught.exception.code, "GRANT_RECEIPT_PENDING")
        recovered = self.authorize()
        self.assertTrue(recovered["ok"])
        self.assertIsNotNone(mg.read_grant_receipt(self.authority))

    def test_dl36_custom_grant_root_outside_candidates_locks_writes(self):
        install_grant_key(self.authority)
        self.authorize()
        other = Path(self.lock_env["MEGA2_DEPLOY_DIR"]) / "secrets" / "mega2"
        other_manifest = write_frozen_manifest(other, challenge_state="clean", deployment_id="dep-other")
        previous = {key: os.environ.get(key) for key in self.lock_env}
        os.environ.update(self.lock_env)
        try:
            foreign = mf.inspect_local_write_authority(
                other_manifest, "backup", read_only=True, authority_root=other,
                docker=AnchorDocker(self.authority),
            )
            self.assertFalse(foreign["allowed"])
            self.assertEqual(foreign["error"]["code"], "AUTHORITY_STATE_BLOCKED")
            with self.assertRaises(br.BackupError) as backup:
                br.preflight_gate(other_manifest, other, docker=AnchorDocker(self.authority))
            self.assertEqual(backup.exception.code, "AUTHORITY_STATE_BLOCKED")
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    def test_dl36_symlink_candidate_manifest_fails_closed(self):
        home = Path(self.lock_env["HOME"])
        grant_root = home / ".mega2" / "secrets" / "mega2"
        self.manifest = write_frozen_manifest(grant_root)
        self.authority = grant_root
        write_cold_proof(grant_root)
        install_grant_key(grant_root)
        self.authorize(manifest_path=self.manifest, authority_root=grant_root)
        other = Path(self.lock_env["MEGA2_DEPLOY_DIR"]) / "secrets" / "mega2"
        other_manifest = write_frozen_manifest(other, challenge_state="clean", deployment_id="dep-other")
        decoy_root = Path(self.lock_env["XDG_CONFIG_HOME"]) / "mega2" / "secrets" / "mega2"
        decoy_manifest = write_frozen_manifest(decoy_root, challenge_state="clean", deployment_id="dep-decoy")
        target = self.root / "symlink-target.json"
        target.write_text(decoy_manifest.read_text(encoding="utf-8"), encoding="utf-8")
        decoy_manifest.unlink()
        decoy_manifest.symlink_to(target)
        previous = {key: os.environ.get(key) for key in self.lock_env}
        os.environ.update(self.lock_env)
        try:
            refused = mf.inspect_local_write_authority(
                other_manifest, "deploy", read_only=True, authority_root=other,
            )
            self.assertFalse(refused["allowed"])
            self.assertEqual(refused["error"]["code"], "AUTHORITY_STATE_BLOCKED")
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    def test_dl36_cold_proof_fields_are_required(self):
        install_grant_key(self.authority)
        cases = (
            {"proven": False, "freeze_seq": 2, "pg": True, "redis": True, "rustfs": True, "mounts": True},
            {"proven": True, "freeze_seq": 2, "pg": False, "redis": True, "rustfs": True, "mounts": True},
            {"proven": True, "freeze_seq": 2, "pg": True, "redis": False, "rustfs": True, "mounts": True},
            {"proven": True, "freeze_seq": 2, "pg": True, "redis": True, "rustfs": False, "mounts": True},
            {"proven": True, "freeze_seq": 2, "pg": True, "redis": True, "rustfs": True, "mounts": False},
            {"proven": True, "freeze_seq": 9, "pg": True, "redis": True, "rustfs": True, "mounts": True},
        )
        for proved in cases:
            with self.assertRaises(mg.MigrateError) as caught:
                self.authorize(cold_proof=lambda _state, _document, proved=proved: dict(proved))
            self.assertEqual(caught.exception.code, "GRANT_COLD_PROOF_REQUIRED")
            self.assertEqual(mf.load_manifest(self.manifest)["challenge_state"], "cutover-frozen")
            self.assertFalse(mg.grant_receipt_path(self.authority).exists())
        fence = self.authority / mg.STORAGE_FENCE_VERIFIED_NAME
        proof = json.loads(fence.read_text(encoding="utf-8"))
        proof["frozen"] = False
        fence.write_text(json.dumps(proof, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.chmod(fence, 0o600)
        with self.assertRaises(mg.MigrateError) as frozen:
            self.authorize()
        self.assertEqual(frozen.exception.code, "GRANT_COLD_PROOF_REQUIRED")
        proof["frozen"] = True
        proof["storage_fence_verified"] = False
        fence.write_text(json.dumps(proof, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.chmod(fence, 0o600)
        with self.assertRaises(mg.MigrateError) as verified:
            self.authorize()
        self.assertEqual(verified.exception.code, "GRANT_COLD_PROOF_REQUIRED")
        proof["storage_fence_verified"] = True
        fence.write_text(json.dumps(proof, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.chmod(fence, 0o600)
        state_path = self.authority / mg.FREEZE_STATE_NAME
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["stage2"]["complete"] = False
        state_path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.chmod(state_path, 0o600)
        with self.assertRaises(mg.MigrateError) as stage2:
            self.authorize()
        self.assertEqual(stage2.exception.code, "GRANT_COLD_PROOF_REQUIRED")

    def test_dl36_grant_conflict_precedes_cold_proof_and_expiry(self):
        install_grant_key(self.authority)

        def exploding(_seed, _message):
            raise RuntimeError("signer crashed after commit")

        with self.assertRaises(RuntimeError):
            self.authorize(sign_fn=exploding)
        recorded = mf.load_manifest(self.manifest)["active_grant"]
        expiry = mg._parse_grant_timestamp(recorded["expires_at_utc"], "expires_at_utc")
        changed = dict(self.fields, revoke_commit=hashlib.sha256(b"conflict-before-proof").hexdigest())
        signed = []

        def signer(seed, message):
            signed.append(message)
            return ed25519.sign(seed, message)

        with self.assertRaises(mg.MigrateError) as crashed:
            self.authorize(payload_fields=changed, cold_proof=None, now=expiry, sign_fn=signer)
        self.assertEqual(crashed.exception.code, "GRANT_CONFLICT")
        self.assertEqual(signed, [])
        first = self.authorize()
        self.assertTrue(first["ok"])
        with self.assertRaises(mg.MigrateError) as published:
            self.authorize(payload_fields=changed, cold_proof=None, sign_fn=signer)
        self.assertEqual(published.exception.code, "GRANT_CONFLICT")
        self.assertEqual(signed, [])

    def test_dl36_unfreeze_shares_authorize_lock_and_rechecks_grant(self):
        install_grant_key(self.authority)
        held = upd.acquire_dual_lock("mega2", authority_root=self.authority, token="hold-unfreeze")
        try:
            with self.assertRaises(mg.MigrateError) as busy:
                mg.run_unfreeze(
                    manifest_path=self.manifest,
                    authority_root=self.authority,
                    docker=AnchorDocker(self.authority),
                    pg=None,
                    tx_id="unfreeze-tx",
                    managed_roles=(),
                    host=None,
                )
            self.assertEqual(busy.exception.code, "AUTHORITY_LOCK_BUSY")
            self.assertEqual(mf.load_manifest(self.manifest)["challenge_state"], "cutover-frozen")
        finally:
            upd.release_dual_lock(held)
        self.authorize()
        with self.assertRaises(mg.MigrateError) as blocked:
            mg.run_unfreeze(
                manifest_path=self.manifest,
                authority_root=self.authority,
                docker=AnchorDocker(self.authority),
                pg=None,
                tx_id="unfreeze-tx",
                managed_roles=(),
                host=None,
            )
        self.assertEqual(blocked.exception.code, "AUTHORITY_STATE_BLOCKED")
        self.assertEqual(mf.load_manifest(self.manifest)["challenge_state"], "migrated-out")


if __name__ == "__main__":
    unittest.main()

