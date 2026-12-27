"""DL-97: first-acceptance 5-tuple binding, DEP-DL-07 before verify-clone, the GC-06
stub, the writable promotable mount and one verify_clone_id for both stages."""
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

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
        self.rows = [(1, "ready", None, 0, None, 0)] if rows is None else list(rows)

    def query(self, sql, params=()):
        self.queries.append(sql)
        return list(self.rows)


class ChangingPg:
    def __init__(self):
        self.queries = []
        self.calls = 0

    def query(self, sql, params=()):
        self.queries.append(sql)
        self.calls += 1
        if self.calls == 1:
            return [(1, "ready", None, 0, None, 0)]
        return [(1, "delivered", "worker-x", 1, None, 3)]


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
        self.assertEqual(result["events"], ["gc06", "verify-clone"])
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
            drained = QuietPg(rows=[(1, "delivered", "worker-x", 1, None, 3)])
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


CLONE_ID = "verify-clone-shared"
PROMOTABLE = "promotable-a"
GATEWAY_CONFIG = "server {\n    listen 443 ssl;\n    if ($host != clone.example.test) { return 421; }\n}\n"
LEASE_ROWS = [
    (1, "ready", "owner-a", 3, "2026-12-17T00:00:00Z", 1),
    (2, "ready", "owner-a", 4, None, 0),
]


def pkt(line):
    payload = line.encode("utf-8") + b"\n"
    return ("%04x" % (len(payload) + 4)).encode("ascii") + payload


def advertisement():
    return pkt("version 2") + pkt("ls-refs") + pkt("fetch=shallow") + b"0000"


class CloneTransport:
    def __init__(self, health=200):
        self.health = health
        self.requests = []

    def __call__(self, method, url, headers, body):
        self.requests.append((method, url))
        path = "/" + url.split("://", 1)[-1].split("/", 1)[1]
        if path == "/api/v1/health":
            return {"status": self.health, "body": b"{}"}
        if path == "/api/openapi.json":
            return {"status": 200, "body": json.dumps({"openapi": "3.0.1", "paths": {}}).encode("utf-8")}
        if path.startswith("/api/v1/repos"):
            return {"status": 200, "body": json.dumps({"items": []}).encode("utf-8")}
        if path.endswith("/mega2.git/info/refs?service=git-upload-pack"):
            return {"status": 200, "body": advertisement()}
        return {"status": 404, "body": b"{}"}


def gateway_connector(*, wrong_host=421, health=200, down=False):
    def send(host, port, request):
        if down:
            raise OSError("clone gateway is down")
        path = request.get("path")
        header = request.get("host_header")
        tls = request.get("tls")
        ca_file = request.get("ca_file")
        if tls is False:
            return {"status": 400, "verified": False}
        if header == "wrong-host.invalid":
            return {"status": wrong_host, "verified": True}
        if header == "unlisted.invalid" or request.get("server_hostname") == "unlisted.invalid":
            return {"status": 421, "verified": False}
        if path == "/api/internal" or str(path or "").startswith("/api/internal"):
            return {"status": 404, "verified": True}
        if ca_file is None:
            return {"status": health, "verified": False}
        return {"status": health, "verified": True}
    return send


class LeasePg:
    def __init__(self, rows):
        self.rows = [tuple(row) for row in rows]
        self.queries = []

    def query(self, sql, params=()):
        self.queries.append(sql)
        return list(self.rows)


class CloneStack:
    def __init__(self, clone_id=CLONE_ID, *, core_target="http://10.9.8.7:18080", promotable_id=PROMOTABLE):
        self.clone_id = clone_id
        self.core_target = core_target
        self.promotable_id = promotable_id
        self.started = []
        self.destroyed = []
        self.running = False

    def start_clone(self, compose):
        self.started.append(compose)
        self.running = True
        network = next(iter(compose["networks"]))
        return {
            "verify_clone_id": compose["verify_clone_id"],
            "promotable_id": self.promotable_id,
            "running": True,
            "stage": compose["stage"],
            "network": network,
            "core_target": self.core_target,
            "gateway_host": "clone.example.test",
            "gateway_port": 18443,
            "gateway_sni": "clone.example.test",
            "gateway_config": GATEWAY_CONFIG,
            "ca_file": "/tmp/clone-ca.crt",
            "target_server_address": "10.9.8.7",
        }

    def destroy_clone(self, clone_id, compose=None):
        self.destroyed.append((clone_id, None if compose is None else compose.get("stage")))
        self.running = False
        return {"removed": True, "verify_clone_id": clone_id}


def live_drivers(stack, pg, **extra):
    drivers = {
        "pg": pg,
        "promotable_id": PROMOTABLE,
        "start_clone": stack.start_clone,
        "destroy_clone": stack.destroy_clone,
        "clone_transport": CloneTransport(),
        "gateway_connector": gateway_connector(),
        "project": "mega2",
        "clone": stack.start_clone(mg.stage12_verify_clone(
            "mega2", image="mega2:verify-clone", verify_clone_id=stack.clone_id, stage=1,
        )),
    }
    drivers.update(extra)
    return drivers


class D152VerifyCloneLivenessTests(unittest.TestCase):
    """DL-152: DL-16/DL-30 liveness without ssl_reject_handshake, and the outbox lease."""

    def test_dl152_dl16_liveness_ignores_ssl_reject_handshake(self):
        stack = CloneStack()
        pg = LeasePg(LEASE_ROWS)
        for flag in (None, False, True):
            drivers = live_drivers(stack, pg)
            result = mg.service_liveness("DL-16", CLONE_ID, ssl_reject_handshake=flag, drivers=drivers)
            self.assertEqual(result["name"], "DL-16")
            self.assertTrue(result["alive"])
            self.assertFalse(result["used_ssl_reject_handshake"])
            self.assertEqual(result["verify_clone_id"], CLONE_ID)
            self.assertTrue(result["isolated"])
            self.assertEqual(result["core_target"], "http://10.9.8.7:18080")
            self.assertTrue(result["detail"]["probes"])
        missing = live_drivers(stack, pg)
        missing["clone"] = dict(missing["clone"], running=False)
        with self.assertRaises(mg.MigrateError) as caught:
            mg.service_liveness("DL-16", CLONE_ID, drivers=missing)
        self.assertEqual(caught.exception.code, "VERIFY_CLONE_LIVENESS")
        live = live_drivers(stack, pg)
        live["clone"] = dict(live["clone"], core_target="http://127.0.0.1:9000")
        with self.assertRaises(mg.MigrateError) as caught:
            mg.service_liveness("DL-16", CLONE_ID, drivers=live)
        self.assertEqual(caught.exception.code, "VERIFY_CLONE_LIVENESS")
        down = live_drivers(stack, pg, clone_transport=CloneTransport(health=503))
        with self.assertRaises(mg.MigrateError) as caught:
            mg.service_liveness("DL-16", CLONE_ID, drivers=down)
        self.assertEqual(caught.exception.code, "VERIFY_CLONE_LIVENESS")

    def test_dl152_dl30_liveness_ignores_ssl_reject_handshake(self):
        stack = CloneStack()
        pg = LeasePg(LEASE_ROWS)
        for flag in (None, False, True):
            drivers = live_drivers(stack, pg)
            results = mg.run_cutover_liveness(CLONE_ID, ssl_reject_handshake=flag, drivers=drivers)
            names = [item["name"] for item in results]
            self.assertEqual(names, ["DL-16", "DL-30"])
            for item in results:
                self.assertTrue(item["alive"])
                self.assertFalse(item["used_ssl_reject_handshake"])
                self.assertEqual(item["verify_clone_id"], CLONE_ID)
                self.assertTrue(item["isolated"])
        self.assertEqual(len({item["verify_clone_id"] for item in results}), 1)
        bad_host = live_drivers(stack, pg, gateway_connector=gateway_connector(wrong_host=200))
        with self.assertRaises(mg.MigrateError) as caught:
            mg.service_liveness("DL-30", CLONE_ID, drivers=bad_host)
        self.assertEqual(caught.exception.code, "VERIFY_CLONE_LIVENESS")
        down = live_drivers(stack, pg, gateway_connector=gateway_connector(down=True))
        with self.assertRaises(mg.MigrateError) as caught:
            mg.run_cutover_liveness(CLONE_ID, drivers=down)
        self.assertEqual(caught.exception.code, "VERIFY_CLONE_LIVENESS")
        other = live_drivers(stack, pg)
        other["clone"] = dict(other["clone"], verify_clone_id="verify-clone-other")
        with self.assertRaises(mg.MigrateError) as caught:
            mg.run_cutover_liveness(CLONE_ID, drivers=other)
        self.assertEqual(caught.exception.code, "VERIFY_CLONE_ID_DIVERGED")
        bare = live_drivers(stack, pg)
        bare.pop("clone")
        with self.assertRaises(mg.MigrateError) as caught:
            mg.run_cutover_liveness("clone-that-was-never-created", drivers=bare)
        self.assertEqual(caught.exception.code, "VERIFY_CLONE_LIVENESS")

    def test_dl152_verify_stack_destroy_leaves_the_outbox_lease(self):
        pg = LeasePg(LEASE_ROWS)
        stack = CloneStack()
        drivers = live_drivers(stack, pg)
        drivers.pop("clone")
        result = mg.run_cutover_stage12(CLONE_ID, drivers=drivers)
        self.assertEqual(result["verify_clone_id"], CLONE_ID)
        self.assertEqual([item["stage"] for item in result["stages"]], [1, 2])
        self.assertEqual(result["stages"][0]["lease_before"], result["stages"][0]["lease_after"])
        self.assertEqual(result["stages"][1]["lease_before"], result["stages"][1]["lease_after"])
        self.assertEqual([item[0] for item in stack.destroyed], [CLONE_ID, CLONE_ID])
        self.assertEqual([item[1] for item in stack.destroyed], [1, 2])
        self.assertEqual(stack.started[0]["verify_clone_id"], stack.started[1]["verify_clone_id"])
        self.assertEqual(stack.started[0]["networks"], stack.started[1]["networks"])
        self.assertEqual(pg.queries[0], mg.OUTBOX_SENTINEL_SQL)
        self.assertIn("lease_owner", pg.queries[0])
        self.assertNotIn("UPDATE", pg.queries[0])

        def destroy_ok(clone_id):
            return {"removed": True, "verify_clone_id": clone_id}

        proof = mg.prove_lease_across_destroy(pg, CLONE_ID, destroy_ok)
        self.assertEqual(proof["before"], proof["after"])
        self.assertEqual(proof["teardown"]["removed"], True)

        mutating = LeasePg(LEASE_ROWS)

        def mutate(clone_id):
            mutating.rows = [
                (1, "ready", "owner-b", 3, "2026-12-17T01:00:00Z", 1),
                (2, "ready", "owner-a", 4, None, 0),
            ]
            return {"removed": True, "verify_clone_id": clone_id}

        with self.assertRaises(mg.MigrateError) as caught:
            mg.prove_lease_across_destroy(mutating, CLONE_ID, mutate)
        self.assertEqual(caught.exception.code, "OUTBOX_LEASE_CHANGED")

        stage_pg = LeasePg(LEASE_ROWS)
        stage_stack = CloneStack()

        def destroy_and_mutate(clone_id, compose=None):
            stage_pg.rows = [
                (1, "ready", "owner-b", 9, "2026-12-17T02:00:00Z", 2),
                (2, "ready", "owner-a", 4, None, 0),
            ]
            return stage_stack.destroy_clone(clone_id, compose)

        stage_drivers = live_drivers(stage_stack, stage_pg, destroy_clone=destroy_and_mutate)
        stage_drivers.pop("clone")
        with self.assertRaises(mg.MigrateError) as caught:
            mg.run_cutover_stage12(CLONE_ID, drivers=stage_drivers)
        self.assertEqual(caught.exception.code, "OUTBOX_LEASE_CHANGED")

        failed = CloneStack()
        failed_drivers = live_drivers(failed, LeasePg(LEASE_ROWS))
        failed_drivers.pop("clone")

        def destroy_fail(clone_id, compose=None):
            return {"removed": False, "verify_clone_id": clone_id}

        failed_drivers["destroy_clone"] = destroy_fail
        with self.assertRaises(mg.MigrateError) as caught:
            mg.run_cutover_stage12(CLONE_ID, drivers=failed_drivers)
        self.assertEqual(caught.exception.code, "VERIFY_CLONE_TEARDOWN_FAILED")

        bare_destroy = lambda clone_id: None
        with self.assertRaises(mg.MigrateError) as caught:
            mg.prove_lease_across_destroy(LeasePg(LEASE_ROWS), CLONE_ID, bare_destroy)
        self.assertEqual(caught.exception.code, "VERIFY_CLONE_TEARDOWN_FAILED")

    def test_dl152_cutover_clis_stay_closed_until_dl154(self):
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
            self.assertIn("MIGRATE_CUTOVER_NOT_YET_ENABLED", err.getvalue())

