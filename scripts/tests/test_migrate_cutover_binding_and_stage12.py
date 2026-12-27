"""DL-97: first-acceptance 5-tuple binding, DEP-DL-07 before verify-clone, the GC-06
stub, the writable promotable mount and one verify_clone_id for both stages."""
import errno
import fcntl
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import ed25519_stdlib as ed25519
from deploy_local.py import manifest as mf
from deploy_local.py import migrator as mg

PASSPHRASE = b"cutover-passphrase"
SEED = bytes(range(32))
OTHER_SEED = bytes(range(32, 64))
ISSUED = datetime(2026, 12, 17, 8, 0, 0, tzinfo=timezone.utc)
EXPIRES = ISSUED + timedelta(seconds=3600)
NOW = ISSUED + timedelta(minutes=5)
SOURCE_DEPLOYMENT = "dep-src"
SOURCE_GENERATION = 4
TARGET_ID = "target-0001"
CHALLENGE = "ab" * 32


def stamp(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def fingerprint(seed=SEED):
    return ed25519.public_key_fingerprint(ed25519.public_key_from_seed(seed))


def grant_receipt(**overrides):
    receipt = {
        "grant_tx_id": "grant-0001",
        "source_deployment_id": SOURCE_DEPLOYMENT,
        "source_generation": SOURCE_GENERATION,
        "target_id": TARGET_ID,
        "target_challenge": CHALLENGE,
        "revoke_commit": "cd" * 64,
        "freeze_seq": 2,
        "final_snapshot_sha256": "ef" * 64,
        "issued_at_utc": stamp(ISSUED),
        "expires_at_utc": stamp(EXPIRES),
    }
    receipt.update(overrides)
    seed = receipt.pop("seed", SEED)
    return mg.sign_cutover_grant(seed, receipt)


def write_manifest(root, **overrides):
    authority = Path(root) / "authority"
    authority.mkdir(mode=0o700, parents=True, exist_ok=True)
    pin = fingerprint()
    document = {
        "manifest_version": 1,
        "project": "mega2",
        "deployment_id": "dep-tgt",
        "generation": 2,
        "challenge_state": "PENDING",
        "active_grant": None,
        "source_grant_key_sha256": pin,
        "pinned_source_grant_key_sha256": pin,
        "target_prepare": {
            "target_id": TARGET_ID,
            "challenge": CHALLENGE,
            "source_grant_key_sha256": pin,
        },
    }
    document.update(overrides)
    path = authority / mf.MANIFEST_NAME
    path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)
    return path


class QuietPg:
    def __init__(self, rows=None):
        self.queries = []
        self.rows = [(1, "pending", None, 0, None, 0)] if rows is None else list(rows)

    def query(self, sql, params=()):
        self.queries.append(sql)
        return list(self.rows)


class ChangingPg:
    """The same `pending` row advancing one lease epoch between the two reads."""

    def __init__(self):
        self.queries = []
        self.calls = 0

    def query(self, sql, params=()):
        self.queries.append(sql)
        self.calls += 1
        if self.calls == 1:
            return [(1, "pending", None, 0, None, 0)]
        return [(1, "pending", None, 1, None, 0)]


class ConcurrentTargetPg:
    """Creates the promotable destination while the proof is running."""

    def __init__(self, target):
        self.target = Path(target)
        self.queries = []
        self.calls = 0
        self.inode = None

    def query(self, sql, params=()):
        self.queries.append(sql)
        self.calls += 1
        if self.calls == 2 and not self.target.exists():
            os.mkdir(str(self.target), 0o700)
            self.inode = os.stat(str(self.target)).st_ino
        return [(1, "pending", None, 0, None, 0)]


def promotable_source(root, *, anchor=True, name="source"):
    source = Path(root) / name
    source.mkdir(parents=True, exist_ok=True)
    (source / "data.txt").write_text("payload", encoding="utf-8")
    if anchor:
        (source / ".mega2-authority.json").write_text('{"deployment_id":"dep-src"}\n', encoding="utf-8")
    return source


class AnchorDocker:
    def __init__(self, authority_root):
        self.root = str(authority_root)

    def run(self, *argv):
        argv = tuple(str(item) for item in argv)
        labels = mf.expected_labels("mega2", "dep-tgt", self.root)
        if argv[:2] == ("inspect", "mega2-auth-mega2"):
            return 0, json.dumps([{
                "Id": "a" * 64,
                "Config": {"Labels": labels},
                "State": {"Running": True},
                "Mounts": [{"Type": "volume", "Name": "mega2-auth-mega2", "RW": False}],
            }]), ""
        if argv[:3] == ("volume", "inspect", "mega2-auth-mega2"):
            return 0, json.dumps([{"Name": "mega2-auth-mega2", "Labels": labels}]), ""
        return 1, "", "No such object"


def write_source_authority(root):
    authority = Path(root) / "source-authority"
    authority.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(authority, 0o700)
    document = mf.new_manifest(
        SOURCE_DEPLOYMENT, "mega2", str(authority), generation=SOURCE_GENERATION,
        challenge_state="cutover-frozen",
    )
    document["freeze_seq"] = 2
    path = mf.manifest_path(authority)
    mf.sync_manifest_durable(path, document)
    mg.write_grant_key_file(mg.grant_key_path(authority), SEED)
    return {"manifest_path": str(path), "authority_root": str(authority)}


def prepared_target(root):
    authority = Path(root) / "authority"
    authority.mkdir(mode=0o700, parents=True, exist_ok=True)
    document = {
        "manifest_version": 1, "project": "mega2", "deployment_id": "dep-tgt", "generation": 2,
        "authority_root": str(authority), "challenge_state": "clean",
    }
    path = authority / mf.MANIFEST_NAME
    path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)
    prepared = mg.prepare_target(
        {"source_grant_key_sha256": fingerprint()},
        drivers={
            "manifest_path": str(path),
            "authority_root": str(authority),
            "target_id": TARGET_ID,
            "docker": AnchorDocker(authority),
        },
    )
    return {
        "manifest_path": str(path),
        "authority_root": str(authority),
        "challenge": prepared["challenge"],
        "revoke_commit": prepared["revoke_commit"],
    }


def authorize_receipt(root, snapshot, *, target_challenge, revoke_commit, **overrides):
    source = write_source_authority(root)
    fields = {
        "source_deployment_id": SOURCE_DEPLOYMENT,
        "source_generation": SOURCE_GENERATION,
        "grant_tx_id": "grant-0001",
        "target_id": TARGET_ID,
        "target_challenge": target_challenge,
        "revoke_commit": revoke_commit,
        "freeze_seq": 2,
        "final_snapshot_sha256": snapshot,
        "issued_at_utc": stamp(ISSUED),
        "expires_at_utc": stamp(EXPIRES),
    }
    fields.update(overrides)
    issued = mg.authorize_cutover(
        manifest_path=source["manifest_path"],
        authority_root=source["authority_root"],
        tx_id=fields["grant_tx_id"],
        payload_fields=fields,
        bundle={"bundle_kind": "cutover", "final_snapshot_sha256": snapshot},
    )
    return issued["receipt"]


def cutover_bundle(root, plaintext=b"cutover-payload"):
    fields = {
        "bundle_kind": "cutover",
        "source_deployment_id": SOURCE_DEPLOYMENT,
        "source_generation": SOURCE_GENERATION,
        "source_grant_pubkey_pem": ed25519.encode_public_key_pem(ed25519.public_key_from_seed(SEED)),
        "source_grant_key_sha256": fingerprint(),
        "project": "mega2",
    }
    envelope = mg.seal_bundle(
        plaintext=plaintext, passphrase=PASSPHRASE, master_salt=b"m" * 16,
        enc_salt=b"e" * 8, header_fields=fields,
    )
    path = Path(root) / "cutover.bundle"
    mg.write_bundle_archive(path, envelope)
    return path, envelope


class D97CutoverBindingTests(unittest.TestCase):
    """DL-97: 5-tuple binding, rebind gate, promotable mount, shared verify clone."""

    def test_dl97_first_acceptance_persists_the_five_tuple(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_manifest(tmp)
            receipt = grant_receipt()
            result = mg.accept_cutover_binding(path, receipt, promotable_id="promotable-a", now=NOW)
            self.assertFalse(result["reentry"])
            self.assertTrue(result["wrote"])
            stored = mf.load_manifest(path)["cutover_binding"]
            self.assertEqual(set(stored), set(mg.BINDING_FIELDS))
            self.assertEqual(stored["grant_tx_id"], "grant-0001")
            self.assertEqual(stored["issued_at_utc"], stamp(ISSUED))
            self.assertEqual(stored["expires_at_utc"], stamp(EXPIRES))
            self.assertEqual(stored["promotable_id"], "promotable-a")
            self.assertEqual(stored["receipt_sha256"], mg.receipt_sha256_for(receipt))
            self.assertEqual(mf.load_manifest(path)["generation"], 2)
            self.assertFalse(mf.pending_sync(path))
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            again = mg.accept_cutover_binding(path, receipt, promotable_id="promotable-a", now=NOW)
            self.assertTrue(again["reentry"])
            self.assertFalse(again["wrote"])

    def test_dl97_second_acceptance_conflicts_per_field(self):
        receipt = grant_receipt()
        stored = mg.cutover_binding_from(receipt, promotable_id="promotable-a")
        replacements = {
            "grant_tx_id": "grant-other",
            "issued_at_utc": stamp(ISSUED + timedelta(seconds=1)),
            "expires_at_utc": stamp(EXPIRES + timedelta(seconds=1)),
            "receipt_sha256": "0" * 64,
            "promotable_id": "promotable-b",
        }
        for field, value in replacements.items():
            incoming = dict(stored)
            incoming[field] = value
            with self.assertRaises(mg.MigrateError) as caught:
                mg.assert_binding_fields(stored, incoming)
            self.assertEqual(caught.exception.code, "GRANT_CONFLICT", field)
            self.assertIn(field, caught.exception.message)
        with tempfile.TemporaryDirectory() as tmp:
            path = write_manifest(tmp)
            mg.accept_cutover_binding(path, receipt, promotable_id="promotable-a", now=NOW)
            before = path.read_bytes()
            conflicts = (
                grant_receipt(grant_tx_id="grant-0002"),
                grant_receipt(issued_at_utc=stamp(ISSUED + timedelta(seconds=1))),
                grant_receipt(expires_at_utc=stamp(EXPIRES + timedelta(seconds=1))),
            )
            fields = ("grant_tx_id", "issued_at_utc", "expires_at_utc")
            for incoming, field in zip(conflicts, fields):
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.accept_cutover_binding(path, incoming, promotable_id="promotable-a", now=NOW)
                self.assertEqual(caught.exception.code, "GRANT_CONFLICT", field)
                self.assertIn(field, caught.exception.message)
                self.assertEqual(path.read_bytes(), before)
            with self.assertRaises(mg.MigrateError) as caught:
                mg.accept_cutover_binding(path, receipt, promotable_id="promotable-b", now=NOW)
            self.assertEqual(caught.exception.code, "GRANT_CONFLICT")
            self.assertIn("promotable_id", caught.exception.message)
            self.assertEqual(path.read_bytes(), before)
            document = mf.load_manifest(path)
            document["cutover_binding"]["receipt_sha256"] = "0" * 64
            path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            os.chmod(path, 0o600)
            tampered = path.read_bytes()
            with self.assertRaises(mg.MigrateError) as caught:
                mg.accept_cutover_binding(path, receipt, promotable_id="promotable-a", now=NOW)
            self.assertEqual(caught.exception.code, "GRANT_CONFLICT")
            self.assertIn("receipt_sha256", caught.exception.message)
            self.assertEqual(path.read_bytes(), tampered)
            revoked = write_manifest(Path(tmp) / "revoked", challenge_state="REVOKED")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.accept_cutover_binding(revoked, receipt, promotable_id="promotable-a", now=NOW)
            self.assertEqual(caught.exception.code, "TARGET_REVOKED")
            clean = write_manifest(Path(tmp) / "clean", challenge_state="clean")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.accept_cutover_binding(clean, receipt, promotable_id="promotable-a", now=NOW)
            self.assertEqual(caught.exception.code, "WRITE_AUTHORITY_FENCED")

    def test_dl97_binding_holds_dual_locks_and_refuses_unpinned_or_bad_grants(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_manifest(tmp)
            receipt = grant_receipt()
            handles = mg.acquire_dual_locks(path.parent, path)
            try:
                before = path.read_bytes()
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.accept_cutover_binding(path, receipt, promotable_id="promotable-a", now=NOW)
                self.assertEqual(caught.exception.code, "TARGET_LOCKS_BUSY")
                self.assertEqual(path.read_bytes(), before)
            finally:
                mg.release_dual_locks(handles)
            unpinned = write_manifest(
                Path(tmp) / "unpinned",
                source_grant_key_sha256="",
                pinned_source_grant_key_sha256="",
                target_prepare={"target_id": TARGET_ID, "challenge": CHALLENGE},
            )
            with self.assertRaises(mg.MigrateError) as caught:
                mg.accept_cutover_binding(unpinned, receipt, promotable_id="promotable-a", now=NOW)
            self.assertEqual(caught.exception.code, "PUBKEY_ANCHOR_MISMATCH")
            self.assertNotIn("cutover_binding", mf.load_manifest(unpinned))
            broken = dict(receipt)
            broken["signature_hex"] = "00" * 64
            with self.assertRaises(mg.MigrateError) as caught:
                mg.accept_cutover_binding(path, broken, promotable_id="promotable-a", now=NOW)
            self.assertEqual(caught.exception.code, "GRANT_SIGNATURE_INVALID")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.accept_cutover_binding(
                    path, receipt, promotable_id="promotable-a", now=EXPIRES + timedelta(seconds=1),
                )
            self.assertEqual(caught.exception.code, "GRANT_EXPIRED")
            foreign = grant_receipt(seed=OTHER_SEED)
            with self.assertRaises(mg.MigrateError) as caught:
                mg.accept_cutover_binding(path, foreign, promotable_id="promotable-a", now=NOW)
            self.assertEqual(caught.exception.code, "PUBKEY_ANCHOR_MISMATCH")

    def test_dl97_reprepare_retires_the_old_binding_and_challenge(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_manifest(tmp)
            receipt = grant_receipt()
            mg.accept_cutover_binding(path, receipt, promotable_id="promotable-a", now=NOW)
            mf.commit_target_revoked(
                path, mf.load_manifest(path), revoke_commit="cd" * 64, receipt_sha256="01" * 32,
            )
            mf.commit_target_reprepared(
                path, mf.load_manifest(path), challenge="12" * 32, target_id=TARGET_ID,
                source_grant_key_sha256=fingerprint(),
            )
            loaded = mf.load_manifest(path)
            self.assertFalse(loaded.get("cutover_binding"))
            self.assertTrue(loaded.get("cutover_binding_history"))
            with self.assertRaises(mg.MigrateError) as caught:
                mg.accept_cutover_binding(path, receipt, promotable_id="promotable-b", now=NOW)
            self.assertEqual(caught.exception.code, "GRANT_CROSS_FIELD_MISMATCH")
            fresh = grant_receipt(target_challenge="12" * 32, grant_tx_id="grant-0002")
            result = mg.accept_cutover_binding(path, fresh, promotable_id="promotable-b", now=NOW)
            self.assertTrue(result["wrote"])
            self.assertEqual(mf.load_manifest(path)["cutover_binding"]["promotable_id"], "promotable-b")

    def test_dl97_binding_reentry_maps_sync_failure_and_recovers(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_manifest(tmp)
            receipt = grant_receipt()

            def boom(_directory):
                raise OSError("directory sync failed")

            with self.assertRaises(mg.MigrateError) as caught:
                mg.accept_cutover_binding(
                    path, receipt, promotable_id="promotable-a", now=NOW, dir_sync=boom,
                )
            self.assertEqual(caught.exception.code, "MANIFEST_SYNC_PENDING")
            self.assertTrue(mf.pending_sync(path))
            with self.assertRaises(mg.MigrateError) as caught:
                mg.accept_cutover_binding(
                    path, receipt, promotable_id="promotable-a", now=NOW, dir_sync=boom,
                )
            self.assertEqual(caught.exception.code, "MANIFEST_SYNC_PENDING")
            self.assertIsInstance(caught.exception, mg.MigrateError)
            recovered = mg.accept_cutover_binding(path, receipt, promotable_id="promotable-a", now=NOW)
            self.assertTrue(recovered["reentry"])
            self.assertFalse(mf.pending_sync(path))

    def test_dl97_run_cutover_import_binds_only_after_preflight(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = prepared_target(tmp)
            bundle, envelope = cutover_bundle(tmp)
            receipt = authorize_receipt(
                tmp, envelope["header"]["final_snapshot_sha256"],
                target_challenge=workspace["challenge"],
                revoke_commit=workspace["revoke_commit"],
            )
            drivers = {
                "manifest_path": workspace["manifest_path"],
                "authority_root": workspace["authority_root"],
                "passphrase": PASSPHRASE,
                "grant_receipt": receipt,
                "now": NOW,
                "promotable_id": "promotable-a",
            }
            before = Path(workspace["manifest_path"]).read_bytes()
            bad = dict(drivers)
            bad["expected_preflight_digest"] = "00" * 32
            with self.assertRaises(mg.MigrateError) as caught:
                mg.run_cutover_import({"archive": str(bundle)}, drivers=bad)
            self.assertEqual(caught.exception.code, "CUTOVER_PREFLIGHT_MISMATCH")
            self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), before)
            result = mg.run_cutover_import({"archive": str(bundle)}, drivers=drivers)
            self.assertTrue(result["ok"])
            self.assertTrue(result["wrote"])
            self.assertEqual(result["binding"]["binding"]["promotable_id"], "promotable-a")
            stored = mf.load_manifest(Path(workspace["manifest_path"]))["cutover_binding"]
            self.assertEqual(stored["grant_tx_id"], "grant-0001")

    def test_dl97_physical_identity_refuses_before_verify_clone(self):
        drivers = {"events": []}
        with self.assertRaises(mg.MigrateError) as caught:
            mg.begin_cutover_verify_clone(
                ["payload/pg-physical-identity.json"], support=False,
                target_server_address="10.1.2.3", drivers=drivers,
            )
        self.assertEqual(caught.exception.code, "MEGA2_IDENTITY_REBIND_UNSUPPORTED")
        self.assertEqual(drivers["events"], [])
        missing = {"events": []}
        with self.assertRaises(mg.MigrateError) as caught:
            mg.begin_cutover_verify_clone(
                iter(["payload/pg-physical-identity.json"]), support=False,
                target_server_address=None, drivers=missing,
            )
        self.assertEqual(caught.exception.code, "MEGA2_IDENTITY_REBIND_UNSUPPORTED")
        self.assertEqual(missing["events"], [])
        supported = {"events": []}
        with self.assertRaises(mg.MigrateError) as caught:
            mg.begin_cutover_verify_clone(
                iter(["payload/pg-physical-identity.json"]), support=True,
                target_server_address=None, drivers=supported,
            )
        self.assertEqual(caught.exception.code, "TARGET_SERVER_ADDRESS_REQUIRED")
        self.assertEqual(supported["events"], [])

    def test_dl97_gc06_stub_rebinds_before_verify_clone(self):
        drivers = {"events": [], "verify_clone_id": "verify-clone-fixed"}
        result = mg.begin_cutover_verify_clone(
            iter(["payload/pg-physical-identity.json"]), support=True,
            target_server_address="10.1.2.3", drivers=drivers,
        )
        self.assertEqual(result["events"], ["gc06", "verify-clone", "liveness"])
        self.assertEqual([entry["name"] for entry in result["liveness"]], ["DL-16", "DL-30"])
        self.assertEqual(result["stub"]["stub"], "GC-06")
        self.assertEqual(result["stub"]["target_server_address"], "10.1.2.3")
        self.assertEqual(result["stub"]["primitive"], "rebind-storage-identity")
        self.assertTrue(result["stub"]["applied"])
        self.assertFalse(result["stub"]["real_positive"])
        self.assertEqual(result["verify_clone_id"], "verify-clone-fixed")
        self.assertTrue(mg.verify_clone_is_isolated(result["compose"]))
        service = next(iter(result["compose"]["services"].values()))
        self.assertEqual(service["environment"]["MEGA2_TARGET_SERVER_ADDRESS"], "10.1.2.3")
        self.assertEqual(service["environment"]["MEGA2_OUTBOX_DISABLED"], "1")
        self.assertEqual(
            service["networks"],
            [mg.cutover_verify_clone_network("verify-clone-fixed")],
        )

    def test_dl97_promotable_mounts_writable_var_lib_mega2(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            source.mkdir()
            nested = source / "nested"
            nested.mkdir()
            (nested / "data.txt").write_text("payload", encoding="utf-8")
            os.chmod(nested / "data.txt", 0o400)
            (source / ".mega2-authority.json").write_text('{"deployment_id":"dep-src"}\n', encoding="utf-8")
            previous = os.umask(0o077)
            try:
                mounted = mg.mount_promotable(
                    source, root / "target", promotable_id="promotable-a",
                    verify_clone_id="verify-clone-fixed",
                )
            finally:
                os.umask(previous)
            payload = Path(mounted["payload_root"])
            self.assertTrue(str(payload).endswith(os.path.join("var", "lib", "mega2")))
            data = payload / "nested" / "data.txt"
            self.assertEqual(data.read_text(encoding="utf-8"), "payload")
            self.assertEqual(os.stat(data).st_mode & 0o777, 0o644)
            self.assertEqual(os.stat(payload).st_mode & 0o777, 0o755)
            self.assertEqual(os.stat(payload / "nested").st_mode & 0o777, 0o755)
            self.assertTrue(mounted["writable"])

    def test_dl97_promotable_isolates_the_source_anchor_in_provenance(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            source.mkdir()
            anchor = '{"deployment_id":"dep-src"}\n'
            (source / ".mega2-authority.json").write_text(anchor, encoding="utf-8")
            (source / "data.txt").write_text("payload", encoding="utf-8")
            mounted = mg.mount_promotable(
                source, root / "target", promotable_id="promotable-a",
                verify_clone_id="verify-clone-fixed",
            )
            provenance = Path(mounted["provenance"][0])
            self.assertEqual(provenance.name, "source-authority-anchor.json")
            self.assertEqual(provenance.parent.name, "provenance")
            self.assertEqual(provenance.read_text(encoding="utf-8"), anchor)
            self.assertFalse((Path(mounted["payload_root"]) / ".mega2-authority.json").exists())
            missing = root / "missing"
            missing.mkdir()
            (missing / "data.txt").write_text("payload", encoding="utf-8")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.mount_promotable(
                    missing, root / "missing-target", promotable_id="promotable-a",
                    verify_clone_id="verify-clone-fixed",
                )
            self.assertEqual(caught.exception.code, "PROVENANCE_ANCHOR_REQUIRED")
            self.assertFalse((root / "missing-target").exists())
            occupied = root / "occupied"
            occupied.mkdir()
            sentinel = occupied / "sentinel.txt"
            sentinel.write_text("keep-me", encoding="utf-8")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.mount_promotable(
                    source, occupied, promotable_id="promotable-a",
                    verify_clone_id="verify-clone-fixed",
                )
            self.assertEqual(caught.exception.code, "PROMOTABLE_TARGET_EXISTS")
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep-me")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.mount_promotable(
                    source, source, promotable_id="promotable-a",
                    verify_clone_id="verify-clone-fixed",
                )
            self.assertEqual(caught.exception.code, "PROMOTABLE_ROOTS_OVERLAP")
            self.assertEqual((source / "data.txt").read_text(encoding="utf-8"), "payload")

    def test_dl97_promotable_load_does_not_start_the_outbox(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            source.mkdir()
            (source / ".mega2-authority.json").write_text("{}\n", encoding="utf-8")
            (source / "data.txt").write_text("payload", encoding="utf-8")
            pg = QuietPg()
            mounted = mg.mount_promotable(
                source, root / "target", promotable_id="promotable-a",
                verify_clone_id="verify-clone-fixed", pg=pg,
            )
            self.assertFalse(mounted["outbox_started"])
            self.assertTrue(mg.assert_promotable_outbox_disabled(mounted, pg))
            self.assertEqual(pg.queries[0], mg.OUTBOX_SENTINEL_SQL)
            self.assertIn("cl_webhook_outbox", pg.queries[0])
            self.assertNotIn("UPDATE", pg.queries[0])
            with self.assertRaises(mg.MigrateError) as caught:
                mg.assert_promotable_outbox_disabled(dict(mounted, outbox_started=True), pg)
            self.assertEqual(caught.exception.code, "PROMOTABLE_OUTBOX_FORBIDDEN")
            drained = QuietPg(rows=[(1, "leased", "worker-x", 1, None, 1)])
            with self.assertRaises(mg.MigrateError) as caught:
                mg.assert_promotable_outbox_disabled(mounted, drained)
            self.assertEqual(caught.exception.code, "PROMOTABLE_OUTBOX_FORBIDDEN")
            empty = QuietPg(rows=[])
            self.assertTrue(mg.assert_promotable_outbox_disabled(mounted, empty))
            changing = ChangingPg()
            before = mg.outbox_sentinel_snapshot(changing)
            with self.assertRaises(mg.MigrateError) as caught:
                mg.assert_promotable_outbox_disabled(mounted, changing, before=before)
            self.assertEqual(caught.exception.code, "PROMOTABLE_OUTBOX_FORBIDDEN")
            none_pg = QuietPg()
            none_pg.query = lambda sql, params=(): None
            with self.assertRaises(mg.MigrateError) as caught:
                mg.assert_promotable_outbox_disabled(mounted, none_pg)
            self.assertEqual(caught.exception.code, "PROMOTABLE_OUTBOX_FORBIDDEN")

    def test_dl97_stage12_reuses_one_verify_clone_id(self):
        pair = mg.stage12_pair("mega2", image="mega2:verify-clone", verify_clone_id="verify-clone-fixed")
        other = mg.stage12_pair("mega2", image="mega2:verify-clone", verify_clone_id="verify-clone-other")
        network = mg.cutover_verify_clone_network("verify-clone-fixed")
        self.assertEqual(pair["verify_clone_id"], "verify-clone-fixed")
        self.assertEqual(pair["stage1"]["verify_clone_id"], pair["stage2"]["verify_clone_id"])
        self.assertEqual(pair["stage1"]["networks"], pair["stage2"]["networks"])
        self.assertTrue(pair["stage1"]["networks"][network]["internal"])
        self.assertNotEqual(pair["stage1"]["networks"], other["stage1"]["networks"])
        self.assertEqual(pair["stage1"]["stage"], 1)
        self.assertEqual(pair["stage2"]["stage"], 2)
        self.assertNotIn("ports", json.dumps(pair["stage1"]["services"]))
        self.assertTrue(mg.verify_clone_is_isolated(pair["stage1"]))
        self.assertTrue(mg.verify_clone_is_isolated(pair["stage2"]))

    def test_dl97_binding_refuses_a_grant_for_another_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_manifest(tmp)
            receipt = grant_receipt(target_id="target-9999")
            before = path.read_bytes()
            with self.assertRaises(mg.MigrateError) as caught:
                mg.accept_cutover_binding(path, receipt, promotable_id="promotable-a", now=NOW)
            self.assertEqual(caught.exception.code, "GRANT_CROSS_FIELD_MISMATCH")
            self.assertIn("target_id", caught.exception.message)
            self.assertEqual(path.read_bytes(), before)
            self.assertNotIn("cutover_binding", mf.load_manifest(path))

    def test_dl97_binding_reentry_reloads_and_reconfirms_the_tuple(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_manifest(tmp)
            receipt = grant_receipt()
            mg.accept_cutover_binding(path, receipt, promotable_id="promotable-a", now=NOW)
            original_reader = mf.load_manifest
            tampered = original_reader(path)
            tampered["cutover_binding"]["promotable_id"] = "promotable-tampered"
            calls = []

            def flipping_reader(target):
                calls.append(Path(target))
                if Path(target) == path and len(calls) >= 2:
                    return json.loads(json.dumps(tampered))
                return original_reader(target)

            with mock.patch.object(mf, "load_manifest", side_effect=flipping_reader):
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.accept_cutover_binding(path, receipt, promotable_id="promotable-a", now=NOW)
            self.assertEqual(caught.exception.code, "GRANT_CONFLICT")
            self.assertIn("promotable_id", caught.exception.message)
            self.assertGreaterEqual(len(calls), 2)

    def test_dl97_promotable_proof_failure_leaves_no_target_and_retries(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            source.mkdir()
            (source / ".mega2-authority.json").write_text("{}\n", encoding="utf-8")
            (source / "data.txt").write_text("payload", encoding="utf-8")
            target = root / "target"
            with self.assertRaises(mg.MigrateError) as caught:
                mg.mount_promotable(
                    source, target, promotable_id="promotable-a",
                    verify_clone_id="verify-clone-fixed", pg=ChangingPg(),
                )
            self.assertEqual(caught.exception.code, "PROMOTABLE_OUTBOX_FORBIDDEN")
            self.assertFalse(target.exists())
            self.assertEqual(
                [item.name for item in root.iterdir() if item.name.startswith(".promotable-stage-")],
                [],
            )
            retried = mg.mount_promotable(
                source, target, promotable_id="promotable-a",
                verify_clone_id="verify-clone-fixed", pg=QuietPg(),
            )
            self.assertTrue(retried["writable"])
            self.assertTrue(Path(retried["payload_root"]).is_dir())

    def test_dl97_promotable_missing_initial_snapshot_is_normalized(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            source.mkdir()
            (source / ".mega2-authority.json").write_text("{}\n", encoding="utf-8")
            (source / "data.txt").write_text("payload", encoding="utf-8")
            target = root / "target"
            empty_pg = QuietPg()
            empty_pg.query = lambda sql, params=(): None
            with self.assertRaises(mg.MigrateError) as caught:
                mg.mount_promotable(
                    source, target, promotable_id="promotable-a",
                    verify_clone_id="verify-clone-fixed", pg=empty_pg,
                )
            self.assertEqual(caught.exception.code, "PROMOTABLE_OUTBOX_FORBIDDEN")
            self.assertFalse(target.exists())
            retried = mg.mount_promotable(
                source, target, promotable_id="promotable-a",
                verify_clone_id="verify-clone-fixed", pg=QuietPg(),
            )
            self.assertTrue(Path(retried["payload_root"]).is_dir())

    def test_dl97_import_conflict_reports_grant_conflict_before_cross_end_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = prepared_target(tmp)
            bundle, envelope = cutover_bundle(tmp)
            snapshot = envelope["header"]["final_snapshot_sha256"]
            receipt = authorize_receipt(
                tmp, snapshot,
                target_challenge=workspace["challenge"],
                revoke_commit=workspace["revoke_commit"],
            )
            drivers = {
                "manifest_path": workspace["manifest_path"],
                "authority_root": workspace["authority_root"],
                "passphrase": PASSPHRASE,
                "grant_receipt": receipt,
                "now": NOW,
                "promotable_id": "promotable-a",
            }
            first = mg.run_cutover_import({"archive": str(bundle)}, drivers=drivers)
            self.assertTrue(first["wrote"])
            before = Path(workspace["manifest_path"]).read_bytes()
            conflict_root = Path(tmp) / "conflict"
            conflict_root.mkdir()
            conflicting = authorize_receipt(
                conflict_root, snapshot,
                target_challenge=workspace["challenge"],
                revoke_commit=workspace["revoke_commit"],
                grant_tx_id="grant-0002",
            )
            conflicting_drivers = dict(drivers, grant_receipt=conflicting)
            with self.assertRaises(mg.MigrateError) as caught:
                mg.run_cutover_import({"archive": str(bundle)}, drivers=conflicting_drivers)
            self.assertEqual(caught.exception.code, "GRANT_CONFLICT")
            self.assertIn("grant_tx_id", caught.exception.message)
            self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), before)

    def test_dl97_outbox_proof_uses_real_row_states_and_the_before_after_digest(self):
        self.assertEqual(mg.OUTBOX_ROW_STATES, ("pending", "leased", "delivered", "dead_letter"))
        for rows, accepted in (
            ([(1, "pending", None, 0, None, 0)], True),
            ([(1, "delivered", None, 1, None, 1)], True),
            ([(1, "dead_letter", None, 3, None, 8)], True),
            ([(1, "leased", "worker-x", 1, None, 1)], False),
            ([(1, "leased", None, 1, None, 1)], False),
            ([(1, "pending", "worker-x", 0, None, 0)], False),
            ([(1, "ready", None, 0, None, 0)], False),
        ):
            pg = QuietPg(rows=rows)
            if accepted:
                self.assertTrue(mg.assert_promotable_outbox_disabled({"outbox_started": False}, pg), rows)
            else:
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.assert_promotable_outbox_disabled({"outbox_started": False}, pg)
                self.assertEqual(caught.exception.code, "PROMOTABLE_OUTBOX_FORBIDDEN", rows)
        # An epoch progression is a legal-looking row on both reads: only the
        # before/after sentinel digest can refuse it.
        reader = ChangingPg()
        first = reader.query(mg.OUTBOX_SENTINEL_SQL, ())[0]
        second = reader.query(mg.OUTBOX_SENTINEL_SQL, ())[0]
        self.assertTrue(mg._promotable_outbox_row_idle(first))
        self.assertTrue(mg._promotable_outbox_row_idle(second))
        self.assertEqual(first[1], second[1])
        self.assertNotEqual(first, second)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = promotable_source(root)
            target = root / "target"
            with self.assertRaises(mg.MigrateError) as caught:
                mg.mount_promotable(
                    source, target, promotable_id="promotable-a",
                    verify_clone_id="verify-clone-fixed", pg=ChangingPg(),
                )
            self.assertEqual(caught.exception.code, "PROMOTABLE_OUTBOX_FORBIDDEN")
            self.assertIn("sentinel", caught.exception.message)
            self.assertFalse(target.exists())
            history = QuietPg(rows=[
                (1, "pending", None, 0, None, 0),
                (2, "delivered", None, 1, None, 1),
                (3, "dead_letter", None, 3, None, 8),
            ])
            mounted = mg.mount_promotable(
                source, target, promotable_id="promotable-a",
                verify_clone_id="verify-clone-fixed", pg=history,
            )
            self.assertTrue(mounted["writable"])
            self.assertEqual(len(history.queries), 2)
            self.assertEqual(history.queries[0], mg.OUTBOX_SENTINEL_SQL)

    def test_dl97_malformed_cutover_binding_refuses_first_acceptance(self):
        receipt = grant_receipt()
        complete = mg.cutover_binding_from(receipt, promotable_id="promotable-a")
        for value, corrupt in (
            ({}, True),
            ("bound", True),
            ({"grant_tx_id": "grant-0001"}, False),
            ({"grant_tx_id": "grant-0001", "promotable_id": "promotable-seed",
              "promotable_active": False}, False),
            (dict(complete, promotable_id=""), False),
        ):
            with tempfile.TemporaryDirectory() as tmp:
                path = write_manifest(tmp, cutover_binding=value)
                before = path.read_bytes()
                if corrupt:
                    with self.assertRaises(mf.AuthorityError) as caught:
                        mf.load_manifest(path)
                    self.assertEqual(caught.exception.code, "MANIFEST_CORRUPT", value)
                else:
                    self.assertEqual(mf.load_manifest(path)["cutover_binding"], value)
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.accept_cutover_binding(path, receipt, promotable_id="promotable-a", now=NOW)
                self.assertEqual(
                    caught.exception.code,
                    "MANIFEST_CORRUPT" if corrupt else "CUTOVER_BINDING_MALFORMED",
                    value,
                )
                self.assertEqual(path.read_bytes(), before)
        with self.assertRaises(mg.MigrateError) as caught:
            mg.stored_cutover_binding({"cutover_binding": {}})
        self.assertEqual(caught.exception.code, "CUTOVER_BINDING_MALFORMED")
        self.assertIsNone(mg.stored_cutover_binding({"cutover_binding": None}))
        self.assertIsNone(mg.stored_cutover_binding({}))
        with tempfile.TemporaryDirectory() as tmp:
            path = write_manifest(tmp, cutover_binding=None)
            result = mg.accept_cutover_binding(path, receipt, promotable_id="promotable-a", now=NOW)
            self.assertTrue(result["wrote"])
            self.assertEqual(result["binding"]["promotable_id"], "promotable-a")
        with tempfile.TemporaryDirectory() as tmp:
            workspace = prepared_target(tmp)
            bundle, envelope = cutover_bundle(tmp)
            receipt = authorize_receipt(
                tmp, envelope["header"]["final_snapshot_sha256"],
                target_challenge=workspace["challenge"],
                revoke_commit=workspace["revoke_commit"],
            )
            manifest = Path(workspace["manifest_path"])
            document = json.loads(manifest.read_text(encoding="utf-8"))
            document["cutover_binding"] = {}
            manifest.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            os.chmod(manifest, 0o600)
            before = manifest.read_bytes()
            drivers = {
                "manifest_path": workspace["manifest_path"],
                "authority_root": workspace["authority_root"],
                "passphrase": PASSPHRASE,
                "grant_receipt": receipt,
                "now": NOW,
                "promotable_id": "promotable-a",
            }
            with self.assertRaises(mg.MigrateError) as caught:
                mg.run_cutover_import({"archive": str(bundle)}, drivers=drivers)
            self.assertIn(caught.exception.code, ("MANIFEST_CORRUPT", "CUTOVER_BINDING_MALFORMED"))
            self.assertEqual(manifest.read_bytes(), before)

    def test_dl97_promotable_staging_is_exclusive_and_publication_never_replaces(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = promotable_source(root)
            foreign = root / ".promotable-stage-0123456789abcdef"
            (foreign / "var" / "lib" / "mega2").mkdir(parents=True)
            sentinel = foreign / "sentinel.txt"
            sentinel.write_text("keep-me", encoding="utf-8")
            with mock.patch.object(mg.secrets, "token_hex", return_value="0123456789abcdef"):
                mounted = mg.mount_promotable(
                    source, root / "target", promotable_id="promotable-a",
                    verify_clone_id="verify-clone-fixed",
                )
            self.assertTrue(Path(mounted["payload_root"]).is_dir())
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep-me")
            stages = sorted(item.name for item in root.iterdir()
                            if item.name.startswith(".promotable-stage-"))
            self.assertEqual(stages, [".promotable-stage-0123456789abcdef"])
            with mock.patch.object(mg.tempfile, "mkdtemp", side_effect=OSError("no space left")):
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.mount_promotable(
                        source, root / "second", promotable_id="promotable-a",
                        verify_clone_id="verify-clone-fixed",
                    )
            self.assertEqual(caught.exception.code, "PROMOTABLE_STAGE_FAILED")
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep-me")
            self.assertFalse((root / "second").exists())
            concurrent_target = root / "third"
            pg = ConcurrentTargetPg(concurrent_target)
            with self.assertRaises(mg.MigrateError) as caught:
                mg.mount_promotable(
                    source, concurrent_target, promotable_id="promotable-a",
                    verify_clone_id="verify-clone-fixed", pg=pg,
                )
            self.assertEqual(caught.exception.code, "PROMOTABLE_TARGET_EXISTS")
            self.assertIsNotNone(pg.inode)
            self.assertTrue(concurrent_target.is_dir())
            self.assertEqual(os.stat(str(concurrent_target)).st_ino, pg.inode)
            self.assertEqual(
                sorted(item.name for item in root.iterdir() if item.name.startswith(".promotable-stage-")),
                [".promotable-stage-0123456789abcdef"],
            )

    def test_dl97_promotable_refuses_symlink_duplicate_anchor_and_nested_overlap(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            linked = promotable_source(root, name="linked")
            (linked / "link.txt").symlink_to(linked / "data.txt")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.mount_promotable(
                    linked, root / "linked-target", promotable_id="promotable-a",
                    verify_clone_id="verify-clone-fixed",
                )
            self.assertEqual(caught.exception.code, "PROMOTABLE_SYMLINK")
            self.assertFalse((root / "linked-target").exists())
            duplicate = promotable_source(root, name="duplicate")
            nested_anchor = duplicate / "nested"
            nested_anchor.mkdir()
            (nested_anchor / ".mega2-authority.json").write_text(
                '{"deployment_id":"dep-src"}\n', encoding="utf-8",
            )
            with self.assertRaises(mg.MigrateError) as caught:
                mg.mount_promotable(
                    duplicate, root / "duplicate-target", promotable_id="promotable-a",
                    verify_clone_id="verify-clone-fixed",
                )
            self.assertEqual(caught.exception.code, "PROVENANCE_ANCHOR_DUPLICATE")
            self.assertFalse((root / "duplicate-target").exists())
            plain = promotable_source(root, name="plain")
            inner = plain / "nested" / "target"
            with self.assertRaises(mg.MigrateError) as caught:
                mg.mount_promotable(
                    plain, inner, promotable_id="promotable-a", verify_clone_id="verify-clone-fixed",
                )
            self.assertEqual(caught.exception.code, "PROMOTABLE_ROOTS_OVERLAP")
            self.assertFalse(inner.exists())
            outer = root / "outer"
            nested_source = promotable_source(outer, name="source")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.mount_promotable(
                    nested_source, outer, promotable_id="promotable-a", verify_clone_id="verify-clone-fixed",
                )
            self.assertEqual(caught.exception.code, "PROMOTABLE_ROOTS_OVERLAP")
            self.assertTrue((nested_source / "data.txt").is_file())

    def test_dl97_verify_clone_id_must_be_canonical(self):
        self.assertEqual(mg.cutover_verify_clone_network("verify-clone-fixed"), "cutover-verify-clone-fixed")
        self.assertEqual(mg.cutover_verify_clone_network("verify-a"), "cutover-verify-a")
        for bad in ("verify.a", "verify a", " verify-a", "verify-a ", "verify/a", "verify:a", "-verify",
                    "Verify-A", "verify-A", "A", "a" * 64):
            with self.assertRaises(mg.MigrateError) as caught:
                mg.cutover_verify_clone_network(bad)
            self.assertEqual(caught.exception.code, "VERIFY_CLONE_ID_INVALID", bad)
        with self.assertRaises(mg.MigrateError) as caught:
            mg.cutover_verify_clone_network("")
        self.assertEqual(caught.exception.code, "VERIFY_CLONE_ID_REQUIRED")
        with self.assertRaises(mg.MigrateError) as caught:
            mg.allocate_verify_clone_id("verify.a")
        self.assertEqual(caught.exception.code, "VERIFY_CLONE_ID_INVALID")
        generated = mg.allocate_verify_clone_id()
        self.assertEqual(mg.cutover_verify_clone_network(generated), "cutover-%s" % generated)
        self.assertEqual(mg.allocate_verify_clone_id("verify-a"), "verify-a")
        with self.assertRaises(mg.MigrateError) as caught:
            mg.stage12_pair("mega2", image="mega2:verify-clone", verify_clone_id="verify.a")
        self.assertEqual(caught.exception.code, "VERIFY_CLONE_ID_INVALID")
        with self.assertRaises(mg.MigrateError) as caught:
            mg.stage12_pair("mega2", image="mega2:verify-clone", verify_clone_id="Verify-A")
        self.assertEqual(caught.exception.code, "VERIFY_CLONE_ID_INVALID")
        self.assertEqual(mg.VERIFY_CLONE_ID_RE.pattern, "^[a-z0-9][a-z0-9_-]{0,62}$")
        pair = mg.stage12_pair("mega2", image="mega2:verify-clone", verify_clone_id="verify-a")
        self.assertEqual(sorted(pair["stage1"]["networks"]), ["cutover-verify-a"])
        self.assertEqual(sorted(pair["stage2"]["networks"]), ["cutover-verify-a"])
        self.assertTrue(pair["stage1"]["networks"]["cutover-verify-a"]["internal"])
        self.assertTrue(pair["stage2"]["networks"]["cutover-verify-a"]["internal"])

    def test_dl97_import_forwards_authority_root_to_the_binding_locks(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = prepared_target(tmp)
            bundle, envelope = cutover_bundle(tmp)
            receipt = authorize_receipt(
                tmp, envelope["header"]["final_snapshot_sha256"],
                target_challenge=workspace["challenge"],
                revoke_commit=workspace["revoke_commit"],
            )
            authority = Path(workspace["authority_root"])
            relocated_dir = Path(tmp) / "moved-manifest"
            relocated_dir.mkdir(mode=0o700)
            relocated = relocated_dir / mf.MANIFEST_NAME
            shutil.copyfile(workspace["manifest_path"], relocated)
            os.chmod(relocated, 0o600)
            Path(workspace["manifest_path"]).unlink()
            drivers = {
                "manifest_path": str(relocated),
                "authority_root": str(authority),
                "passphrase": PASSPHRASE,
                "grant_receipt": receipt,
                "now": NOW,
                "promotable_id": "promotable-a",
            }
            handle = os.open(str(authority / "authority.lock"), os.O_RDWR | os.O_CREAT, 0o600)
            os.fchmod(handle, 0o600)
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                before = relocated.read_bytes()
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.run_cutover_import({"archive": str(bundle)}, drivers=drivers)
                self.assertEqual(caught.exception.code, "TARGET_LOCKS_BUSY")
                self.assertEqual(relocated.read_bytes(), before)
                self.assertFalse((relocated_dir / "authority.lock").exists())
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)
                os.close(handle)
            result = mg.run_cutover_import({"archive": str(bundle)}, drivers=drivers)
            self.assertTrue(result["wrote"])
            stored = json.loads(relocated.read_text(encoding="utf-8"))["cutover_binding"]
            self.assertEqual(stored["promotable_id"], "promotable-a")

    def test_dl97_first_binding_maps_a_publication_os_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_manifest(tmp)
            receipt = grant_receipt()
            before = path.read_bytes()
            with mock.patch.object(mf, "sync_manifest_durable", side_effect=OSError(errno.EIO, "disk error")):
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.accept_cutover_binding(path, receipt, promotable_id="promotable-a", now=NOW)
            self.assertEqual(caught.exception.code, "MANIFEST_SYNC_PENDING")
            self.assertEqual(path.read_bytes(), before)
            recovered = mg.accept_cutover_binding(path, receipt, promotable_id="promotable-a", now=NOW)
            self.assertTrue(recovered["wrote"])

    def test_dl97_abandon_and_wipe_retire_the_old_binding_for_a_fresh_acceptance(self):
        for mode in ("abandon", "wipe"):
            with tempfile.TemporaryDirectory() as tmp:
                path = write_manifest(tmp)
                receipt = grant_receipt()
                mg.accept_cutover_binding(path, receipt, promotable_id="promotable-a", now=NOW)
                mf.commit_target_revoked(
                    path, mf.load_manifest(path), revoke_commit="cd" * 64, receipt_sha256="01" * 32,
                )
                clean = mf.commit_target_clean(
                    path, mf.load_manifest(path), mode=mode, challenge=CHALLENGE,
                )
                self.assertEqual(clean["challenge_state"], "clean", mode)
                self.assertIsNone(clean["cutover_binding"], mode)
                self.assertEqual(len(clean["cutover_binding_history"]), 1, mode)
                self.assertEqual(clean["cutover_binding_history"][0]["grant_tx_id"], "grant-0001", mode)
                self.assertEqual(mf.target_revoke_residue_total(clean), 0, mode)
                on_disk = mf.load_manifest(path)
                self.assertIsNone(on_disk["cutover_binding"], mode)
                self.assertEqual(len(on_disk["cutover_binding_history"]), 1, mode)
                mg.commit_target_prepared(
                    path, clean, challenge="12" * 32, target_id=TARGET_ID,
                    source_grant_key_sha256=fingerprint(),
                )
                fresh = grant_receipt(target_challenge="12" * 32, grant_tx_id="grant-0002")
                result = mg.accept_cutover_binding(
                    path, fresh, promotable_id="promotable-b", now=NOW,
                )
                self.assertTrue(result["wrote"], mode)
                self.assertFalse(result["reentry"], mode)
                stored = mf.load_manifest(path)["cutover_binding"]
                self.assertEqual(stored["grant_tx_id"], "grant-0002", mode)
                self.assertEqual(stored["promotable_id"], "promotable-b", mode)
                self.assertEqual(len(mf.load_manifest(path)["cutover_binding_history"]), 1, mode)

    def test_dl97_publication_fails_closed_without_atomic_no_replace_rename(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = promotable_source(root)
            target = root / "target"
            with mock.patch.object(mg, "_no_replace_rename", return_value=False):
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.mount_promotable(
                        source, target, promotable_id="promotable-a",
                        verify_clone_id="verify-clone-fixed", pg=QuietPg(),
                    )
            self.assertEqual(caught.exception.code, "PROMOTABLE_PUBLISH_UNSUPPORTED")
            self.assertFalse(target.exists())
            self.assertEqual(
                [item.name for item in root.iterdir() if item.name.startswith(".promotable-stage-")], [],
            )
            with mock.patch.object(mg, "_no_replace_rename", side_effect=KeyboardInterrupt("stop")):
                with self.assertRaises(KeyboardInterrupt):
                    mg.mount_promotable(
                        source, target, promotable_id="promotable-a",
                        verify_clone_id="verify-clone-fixed", pg=QuietPg(),
                    )
            self.assertFalse(target.exists())
            self.assertEqual(
                [item.name for item in root.iterdir() if item.name.startswith(".promotable-stage-")], [],
            )
            mounted = mg.mount_promotable(
                source, target, promotable_id="promotable-a",
                verify_clone_id="verify-clone-fixed", pg=QuietPg(),
            )
            self.assertTrue(Path(mounted["payload_root"]).is_dir())

    def test_dl97_schema_manifest_dir_sync_failure_keeps_one_binding_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = write_manifest(
                root, schema_version=mf.SCHEMA_VERSION, authority_root=str(root / "authority"),
            )
            receipt = grant_receipt()

            def boom(_directory):
                raise OSError("directory sync failed")

            with self.assertRaises(mg.MigrateError) as caught:
                mg.accept_cutover_binding(
                    path, receipt, promotable_id="promotable-a", now=NOW, dir_sync=boom,
                )
            self.assertEqual(caught.exception.code, "MANIFEST_SYNC_PENDING")
            self.assertTrue(mf.pending_sync(path))
            with self.assertRaises(mg.MigrateError) as caught:
                mg.accept_cutover_binding(
                    path, receipt, promotable_id="promotable-a", now=NOW, dir_sync=boom,
                )
            self.assertEqual(caught.exception.code, "MANIFEST_SYNC_PENDING")
            self.assertIsInstance(caught.exception, mg.MigrateError)
            self.assertTrue(mf.pending_sync(path))
            recovered = mg.accept_cutover_binding(
                path, receipt, promotable_id="promotable-a", now=NOW,
            )
            self.assertTrue(recovered["reentry"])
            self.assertFalse(mf.pending_sync(path))
            self.assertEqual(mf.load_manifest(path)["cutover_binding"]["grant_tx_id"], "grant-0001")

    def test_dl97_second_lock_failure_unwinds_the_first_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_manifest(tmp)
            receipt = grant_receipt()
            blocked = path.with_suffix(".lock")
            blocked.mkdir()
            with self.assertRaises(mg.MigrateError) as caught:
                mg.accept_cutover_binding(path, receipt, promotable_id="promotable-a", now=NOW)
            self.assertEqual(caught.exception.code, "TARGET_LOCK_UNAVAILABLE")
            self.assertNotIn("cutover_binding", mf.load_manifest(path))
            authority_lock = path.parent / "authority.lock"
            probe = os.open(str(authority_lock), os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(probe, fcntl.LOCK_UN)
            finally:
                os.close(probe)
            blocked.rmdir()
            result = mg.accept_cutover_binding(path, receipt, promotable_id="promotable-a", now=NOW)
            self.assertTrue(result["wrote"])
            self.assertEqual(result["binding"]["grant_tx_id"], "grant-0001")

    def test_dl97_cutover_clis_stay_closed(self):
        self.assertFalse(mg.MIGRATE_CUTOVER_CLI_OPEN)
        self.assertFalse(mg.MIGRATE_CUTOVER_EXPORT_CLI_OPEN)
        self.assertFalse(mg.MIGRATE_AUTHORIZE_CUTOVER_CLI_OPEN)
        for argv in (
            ["export", "--intent=cutover", "/nonexistent.tar"],
            ["authorize-cutover"],
            ["import", "--intent=cutover", "/nonexistent.tar"],
            ["cutover"],
        ):
            out, err = io.StringIO(), io.StringIO()
            self.assertEqual(mg.migrate_cli(argv, out=out, err=err), 2, argv)
            observed = json.loads(err.getvalue())["error"]["code"]
            self.assertEqual(observed, "MIGRATE_CUTOVER_NOT_YET_ENABLED", argv)
