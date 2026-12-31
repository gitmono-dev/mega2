"""DL-23: `--intent=cutover` three-way pubkey anchor, length-framed snapshot/MAC
recomputation and the offline Ed25519 verification of the 10-field grant receipt."""
import copy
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
SOURCE_DEPLOYMENT = "dep-src"
SOURCE_GENERATION = 4
TARGET_ID = "target-0001"


def stamp(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def public_pem(seed=SEED):
    return ed25519.encode_public_key_pem(ed25519.public_key_from_seed(seed))


def fingerprint(seed=SEED):
    return ed25519.public_key_fingerprint(ed25519.public_key_from_seed(seed))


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


def header_fields(*, seed=SEED, source_deployment_id=SOURCE_DEPLOYMENT, source_generation=SOURCE_GENERATION,
                  pem=None, declared=None):
    pem = public_pem(seed) if pem is None else pem
    declared = fingerprint(seed) if declared is None else declared
    return {
        "bundle_kind": "cutover",
        "source_deployment_id": source_deployment_id,
        "source_generation": source_generation,
        "source_grant_pubkey_pem": pem,
        "source_grant_key_sha256": declared,
        "project": "mega2",
    }


def cutover_envelope(plaintext, *, kind="cutover", header_extra=None, seed=SEED):
    fields = header_fields(seed=seed)
    fields["bundle_kind"] = kind
    fields.update(header_extra or {})
    return mg.seal_bundle(
        plaintext=plaintext, passphrase=PASSPHRASE, master_salt=b"m" * 16,
        enc_salt=b"e" * 8, header_fields=fields,
    )


def cutover_bundle(root, plaintext=b"cutover-payload", **kwargs):
    path = Path(root) / "cutover.bundle"
    envelope = cutover_envelope(plaintext, **kwargs)
    mg.write_bundle_archive(path, envelope)
    return path, envelope


def authorize_receipt(root, snapshot, *, target_challenge, revoke_commit, **overrides):
    """The source's signed 10-field grant receipt, in the DL-36 production shape.

    `mg.sign_cutover_grant` emits exactly the receipt `authorize_cutover()` writes
    (`signature_hex`, `source_grant_pubkey_pem`, `source_grant_key_sha256`,
    `receipt_sha256`, `bundle_kind`). Issuing it through the source-side
    `authorize_cutover` would additionally need the DL-36 cold-freeze proofs and
    would refuse the cross-end mismatches these target-side tests inject, so the
    receipt is signed directly with the source grant key. `root` is kept for the
    call sites' per-receipt scratch layout.
    """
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
    return mg.sign_cutover_grant(SEED, fields)


def prepared_target(testcase, root, *, seed=SEED):
    authority = Path(root) / "secrets" / "mega2"
    authority.mkdir(mode=0o700, parents=True, exist_ok=True)
    document = {
        "manifest_version": 1, "project": "mega2", "deployment_id": "dep-tgt", "generation": 2,
        "authority_root": str(authority), "challenge_state": "clean",
    }
    path = authority / mf.MANIFEST_NAME
    path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)
    docker = provision_write_authority(testcase, authority, document["deployment_id"])
    prepared = mg.prepare_target(
        {"source_grant_key_sha256": fingerprint(seed)},
        drivers={
            "manifest_path": str(path),
            "authority_root": str(authority),
            "target_id": TARGET_ID,
            "docker": docker,
        },
    )
    return {
        "manifest_path": str(path),
        "authority_root": str(authority),
        "fingerprint": fingerprint(seed),
        "challenge": prepared["challenge"],
        "revoke_commit": prepared["revoke_commit"],
        "target_id": TARGET_ID,
        "docker": docker,
    }


def drivers_for(workspace, receipt, **extra):
    drivers = {
        "manifest_path": workspace["manifest_path"],
        "authority_root": workspace["authority_root"],
        "passphrase": PASSPHRASE,
        "grant_receipt": receipt,
        "now": ISSUED + timedelta(minutes=1),
        "docker": workspace["docker"],
    }
    drivers.update(extra)
    return drivers


def ready_case(testcase, tmp, *, plaintext=b"cutover-payload", receipt_overrides=None, header_extra=None):
    workspace = prepared_target(testcase, tmp)
    bundle, envelope = cutover_bundle(tmp, plaintext=plaintext, header_extra=header_extra)
    receipt = authorize_receipt(
        tmp, envelope["header"]["final_snapshot_sha256"],
        target_challenge=workspace["challenge"],
        revoke_commit=workspace["revoke_commit"],
        **(receipt_overrides or {}),
    )
    return workspace, bundle, envelope, receipt


class D23CutoverImportTests(unittest.TestCase):
    """DL-23: three-way anchor, framed recomputation, Ed25519 and the TTL bound."""

    def test_dl23_cutover_import_blocks_revoked_with_target_revoked(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = prepared_target(self, tmp)
            document = mf.load_manifest(Path(workspace["manifest_path"]))
            document["challenge_state"] = "REVOKED"
            Path(workspace["manifest_path"]).write_text(json.dumps(document, indent=2, sort_keys=True) + "\n")
            os.chmod(workspace["manifest_path"], 0o600)
            before = Path(workspace["manifest_path"]).read_bytes()
            listing = sorted(path.name for path in Path(workspace["authority_root"]).iterdir())
            with self.assertRaises(mg.MigrateError) as caught:
                mg.cutover_import_authority(workspace["manifest_path"], workspace["authority_root"],
                                             docker=workspace["docker"])
            self.assertEqual(caught.exception.code, "TARGET_REVOKED")
            bundle, envelope = cutover_bundle(tmp)
            receipt = authorize_receipt(
                tmp, envelope["header"]["final_snapshot_sha256"],
                target_challenge=workspace["challenge"], revoke_commit=workspace["revoke_commit"],
            )
            with self.assertRaises(mg.MigrateError) as caught:
                mg.run_cutover_import({"archive": str(bundle)}, drivers=drivers_for(workspace, receipt))
            self.assertEqual(caught.exception.code, "TARGET_REVOKED")
            self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), before)
            self.assertEqual(sorted(path.name for path in Path(workspace["authority_root"]).iterdir()), listing)
            pending = prepared_target(self, Path(tmp) / "pending")
            info = mg.cutover_import_authority(pending["manifest_path"], pending["authority_root"],
                                              docker=pending["docker"])
            self.assertTrue(info["allowed"])
            self.assertEqual(info["op"], "migrate_import_cutover")
            self.assertTrue(info["read_only"])

    def test_dl23_three_way_pubkey_anchor_must_agree(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace, bundle, envelope, receipt = ready_case(self, tmp)
            self.assertEqual(mg.grant_public_fingerprint(receipt), workspace["fingerprint"])
            self.assertEqual(
                mg.assert_three_way_pubkey_anchor(
                    receipt, target_pinned=workspace["fingerprint"],
                    manifest_pinned=workspace["fingerprint"], archive_header=envelope["header"],
                ),
                workspace["fingerprint"],
            )
            for kwargs in (
                {"target_pinned": "00" * 32, "manifest_pinned": workspace["fingerprint"]},
                {"target_pinned": workspace["fingerprint"], "manifest_pinned": "00" * 32},
                {"target_pinned": workspace["fingerprint"], "manifest_pinned": workspace["fingerprint"],
                 "observed": "00" * 32},
                {"target_pinned": "", "manifest_pinned": workspace["fingerprint"]},
            ):
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.assert_three_way_pubkey_anchor(receipt, archive_header=envelope["header"], **kwargs)
                self.assertEqual(caught.exception.code, "PUBKEY_ANCHOR_MISMATCH")
            foreign = cutover_envelope(b"cutover-payload", seed=OTHER_SEED)
            with self.assertRaises(mg.MigrateError) as caught:
                mg.assert_three_way_pubkey_anchor(
                    receipt, target_pinned=workspace["fingerprint"],
                    manifest_pinned=workspace["fingerprint"], archive_header=foreign["header"],
                )
            self.assertEqual(caught.exception.code, "PUBKEY_ANCHOR_MISMATCH")
            bare = prepared_target(self, Path(tmp) / "bare")
            document = mf.load_manifest(Path(bare["manifest_path"]))
            self.assertEqual(document["source_grant_key_sha256"], bare["fingerprint"])
            self.assertEqual(document["pinned_source_grant_key_sha256"], bare["fingerprint"])
            self.assertNotIn("pubkey", receipt)
            self.assertIn("signature_hex", receipt)
            self.assertIn("source_grant_pubkey_pem", receipt)
            result = mg.run_cutover_import({"archive": str(bundle)}, drivers=drivers_for(workspace, receipt))
            self.assertTrue(result["ok"])
            self.assertFalse(result["wrote"])
            self.assertEqual(result["anchor"], workspace["fingerprint"])

    def test_dl23_pubkey_anchor_runs_before_the_signature_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace, bundle, envelope, receipt = ready_case(self, tmp)
            document = mf.load_manifest(Path(workspace["manifest_path"]))
            document["pinned_source_grant_key_sha256"] = "00" * 32
            Path(workspace["manifest_path"]).write_text(json.dumps(document, indent=2, sort_keys=True) + "\n")
            os.chmod(workspace["manifest_path"], 0o600)
            receipt = dict(receipt)
            receipt["signature_hex"] = "00" * 64
            before = Path(workspace["manifest_path"]).read_bytes()
            with self.assertRaises(mg.MigrateError) as caught:
                mg.run_cutover_import({"archive": str(bundle)}, drivers=drivers_for(workspace, receipt))
            self.assertEqual(caught.exception.code, "PUBKEY_ANCHOR_MISMATCH")
            self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), before)

    def test_dl23_recomputed_snapshot_and_outer_hmac_refuse_a_tampered_bundle(self):
        envelope = cutover_envelope(b"payload" * 8)
        header, plaintext = mg.stream_decrypt_with_payload_mac(envelope, passphrase=PASSPHRASE)
        self.assertEqual(header["bundle_kind"], "cutover")
        self.assertEqual(plaintext, b"payload" * 8)
        canonical = mg.canonical_header_bytes(header)
        self.assertEqual(
            mg.final_snapshot_sha256(
                canonical, bytes.fromhex(header["master_salt_hex"]),
                bytes.fromhex(header["enc_salt_hex"]), envelope["raw_ciphertext"],
            ),
            header["final_snapshot_sha256"],
        )
        tampered_snapshot = copy.deepcopy(envelope)
        tampered_snapshot["header"]["final_snapshot_sha256"] = "0" * 64
        with self.assertRaises(mg.MigrateError) as caught:
            mg.stream_decrypt_with_payload_mac(tampered_snapshot, passphrase=PASSPHRASE)
        self.assertEqual(caught.exception.code, "BUNDLE_SNAPSHOT_MISMATCH")
        tampered_mac = copy.deepcopy(envelope)
        tampered_mac["header"]["mac_hex"] = "0" * 64
        with self.assertRaises(mg.MigrateError) as caught:
            mg.stream_decrypt_with_payload_mac(tampered_mac, passphrase=PASSPHRASE)
        self.assertEqual(caught.exception.code, "BUNDLE_MAC_MISMATCH")
        drill = cutover_envelope(b"payload" * 8, kind="drill")
        with self.assertRaises(mg.MigrateError) as caught:
            mg.stream_decrypt_with_payload_mac(drill, passphrase=PASSPHRASE)
        self.assertEqual(caught.exception.code, "CUTOVER_BUNDLE_REQUIRED")

    def test_dl23_streaming_decrypt_recomputes_payload_mac_and_rejects_a_swapped_payload(self):
        envelope = cutover_envelope(b"original-payload" * 4)
        swapped = cutover_envelope(b"swapped--payload" * 4)
        envelope["raw_ciphertext"] = swapped["raw_ciphertext"]
        header = dict(envelope["header"])
        master_salt = bytes.fromhex(header["master_salt_hex"])
        enc_salt = bytes.fromhex(header["enc_salt_hex"])
        raw_ciphertext = envelope["raw_ciphertext"]
        canonical = mg.canonical_header_bytes(header)
        envelope["header"]["final_snapshot_sha256"] = mg.final_snapshot_sha256(
            canonical, master_salt, enc_salt, raw_ciphertext,
        )
        _, k_mac = mg.derive_master_keys(PASSPHRASE, master_salt)
        envelope["header"]["mac_hex"] = mg.outer_mac_hex(
            k_mac, mg.canonical_header_bytes(envelope["header"]), master_salt, enc_salt, raw_ciphertext,
            envelope["header"]["final_snapshot_sha256"],
        )
        with self.assertRaises(mg.MigrateError) as caught:
            mg.stream_decrypt_with_payload_mac(envelope, passphrase=PASSPHRASE)
        self.assertEqual(caught.exception.code, "BUNDLE_PAYLOAD_MAC_MISMATCH")
        self.assertEqual(
            mg.streamed_payload_mac(k_mac, b"original-payload" * 4, chunk=7),
            mg.payload_mac(k_mac, b"original-payload" * 4),
        )
        wide = cutover_envelope(b"x" * (3 * mg.CUTOVER_PAYLOAD_CHUNK))
        stats = {}
        header, plaintext = mg.stream_decrypt_with_payload_mac(wide, passphrase=PASSPHRASE, stats=stats)
        self.assertEqual(plaintext, b"x" * (3 * mg.CUTOVER_PAYLOAD_CHUNK))
        self.assertGreaterEqual(stats["chunks"], 3)
        self.assertLess(stats["first_chunk"], len(plaintext))
        self.assertEqual(len(stats["payload_sha256"]), 64)
        self.assertNotIn("payload_sha256", header)

    def test_dl23_ed25519_rejects_a_broken_ten_field_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = prepared_target(self, tmp)
            bundle, envelope = cutover_bundle(tmp)
            receipt = authorize_receipt(
                tmp, envelope["header"]["final_snapshot_sha256"],
                target_challenge=workspace["challenge"], revoke_commit=workspace["revoke_commit"],
            )
            self.assertTrue(mg.verify_grant_receipt(receipt))
            payload = mg.verify_cutover_grant(receipt, now=ISSUED + timedelta(minutes=5))
            self.assertEqual(sorted(payload), sorted(mg.CUTOVER_GRANT_FIELDS))
            self.assertEqual(len(mg.CUTOVER_GRANT_FIELDS), 10)
            self.assertTrue(ed25519.verify(
                ed25519.public_key_from_seed(SEED), mg.grant_signing_bytes(receipt),
                bytes.fromhex(receipt["signature_hex"]),
            ))
            missing = dict(receipt)
            missing.pop("freeze_seq")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.verify_cutover_grant(missing, now=ISSUED)
            self.assertEqual(caught.exception.code, "GRANT_FIELDS_INCOMPLETE")
            forged = dict(receipt)
            forged["source_generation"] = 9
            with self.assertRaises(mg.MigrateError) as caught:
                mg.verify_cutover_grant(forged, now=ISSUED)
            self.assertEqual(caught.exception.code, "GRANT_SIGNATURE_INVALID")
            extra = dict(receipt)
            extra["grant_extra"] = "surprise"
            with self.assertRaises(mg.MigrateError) as caught:
                mg.verify_cutover_grant(extra, now=ISSUED)
            self.assertEqual(caught.exception.code, "GRANT_FIELDS_INVALID")
            short = dict(receipt)
            short["signature_hex"] = "ab"
            with self.assertRaises(mg.MigrateError) as caught:
                mg.verify_cutover_grant(short, now=ISSUED)
            self.assertEqual(caught.exception.code, "GRANT_SIGNATURE_INVALID")
            inverted = mg.sign_cutover_grant(SEED, dict(receipt, expires_at_utc=receipt["issued_at_utc"]))
            with self.assertRaises(mg.MigrateError) as caught:
                mg.verify_cutover_grant(inverted, now=ISSUED)
            self.assertEqual(caught.exception.code, "GRANT_FIELDS_INVALID")

    def test_dl23_expired_grant_in_pending_answers_grant_expired(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace, bundle, envelope, receipt = ready_case(self, tmp)
            with self.assertRaises(mg.MigrateError) as caught:
                mg.verify_cutover_grant(receipt, now=EXPIRES + timedelta(seconds=1))
            self.assertEqual(caught.exception.code, "GRANT_EXPIRED")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.verify_cutover_grant(receipt, now=ISSUED - timedelta(seconds=1))
            self.assertEqual(caught.exception.code, "GRANT_NOT_YET_VALID")
            before = Path(workspace["manifest_path"]).read_bytes()
            with self.assertRaises(mg.MigrateError) as caught:
                mg.run_cutover_import(
                    {"archive": str(bundle)},
                    drivers=drivers_for(workspace, receipt, now=EXPIRES + timedelta(seconds=30)),
                )
            self.assertEqual(caught.exception.code, "GRANT_EXPIRED")
            self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), before)

    def test_dl23_preflight_digest_mismatch_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace, bundle, envelope, receipt = ready_case(self, tmp)
            document = mf.load_manifest(Path(workspace["manifest_path"]))
            document["cutover_binding"] = {
                "grant_tx_id": "grant-0001",
                "promotable_id": "promotable-seed",
                "promotable_active": False,
            }
            Path(workspace["manifest_path"]).write_text(json.dumps(document, indent=2, sort_keys=True) + "\n")
            os.chmod(workspace["manifest_path"], 0o600)
            before = Path(workspace["manifest_path"]).read_bytes()
            listing = sorted(path.name for path in Path(workspace["authority_root"]).iterdir())
            with self.assertRaises(mg.MigrateError) as caught:
                mg.run_cutover_import(
                    {"archive": str(bundle)},
                    drivers=drivers_for(workspace, receipt, expected_preflight_digest="0" * 64),
                )
            self.assertEqual(caught.exception.code, "CUTOVER_PREFLIGHT_MISMATCH")
            self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), before)
            self.assertEqual(sorted(path.name for path in Path(workspace["authority_root"]).iterdir()), listing)
            kept = mf.load_manifest(Path(workspace["manifest_path"]))
            self.assertEqual(kept["cutover_binding"]["promotable_id"], "promotable-seed")
            self.assertFalse((Path(tmp) / "promotable").exists())

    def test_dl23_cross_end_fields_must_match_the_receipt_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace, bundle, envelope, receipt = ready_case(self, tmp)
            payload = mg.verify_cutover_grant(receipt, now=ISSUED + timedelta(minutes=1))
            document = mf.load_manifest(Path(workspace["manifest_path"]))
            record = mg.local_cross_end_record(document, envelope["header"], workspace["authority_root"], payload)
            self.assertEqual(len(mg.CUTOVER_CROSS_FIELDS), 7)
            self.assertEqual(mg.assert_cross_end_fields_match(payload, record), mg.cross_end_fields(payload))
            for field in mg.CUTOVER_CROSS_FIELDS:
                broken = dict(record, **{field: "divergent"})
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.assert_cross_end_fields_match(payload, broken)
                self.assertEqual(caught.exception.code, "GRANT_CROSS_FIELD_MISMATCH", field)
                self.assertIn(field, caught.exception.message)
            result = mg.run_cutover_import({"archive": str(bundle)}, drivers=drivers_for(workspace, receipt))
            self.assertTrue(result["ok"])
            self.assertFalse(result["wrote"])
            self.assertEqual(result["header"]["bundle_kind"], "cutover")
            self.assertEqual(len(result["preflight_digest"]), 64)
            foreign = authorize_receipt(
                Path(tmp) / "foreign", envelope["header"]["final_snapshot_sha256"],
                target_challenge=workspace["challenge"], revoke_commit=workspace["revoke_commit"],
                final_snapshot_sha256="11" * 32,
            )
            before = Path(workspace["manifest_path"]).read_bytes()
            with self.assertRaises(mg.MigrateError) as caught:
                mg.run_cutover_import({"archive": str(bundle)}, drivers=drivers_for(workspace, foreign))
            self.assertEqual(caught.exception.code, "GRANT_CROSS_FIELD_MISMATCH")
            self.assertIn("final_snapshot_sha256", caught.exception.message)
            other_deploy = authorize_receipt(
                Path(tmp) / "deploy", envelope["header"]["final_snapshot_sha256"],
                target_challenge=workspace["challenge"], revoke_commit=workspace["revoke_commit"],
                source_deployment_id="OTHER-DEPLOYMENT",
            )
            with self.assertRaises(mg.MigrateError) as caught:
                mg.run_cutover_import({"archive": str(bundle)}, drivers=drivers_for(workspace, other_deploy))
            self.assertEqual(caught.exception.code, "GRANT_CROSS_FIELD_MISMATCH")
            self.assertIn("source_deployment_id", caught.exception.message)
            other_gen = authorize_receipt(
                Path(tmp) / "gen", envelope["header"]["final_snapshot_sha256"],
                target_challenge=workspace["challenge"], revoke_commit=workspace["revoke_commit"],
                source_generation=99,
            )
            with self.assertRaises(mg.MigrateError) as caught:
                mg.run_cutover_import({"archive": str(bundle)}, drivers=drivers_for(workspace, other_gen))
            self.assertEqual(caught.exception.code, "GRANT_CROSS_FIELD_MISMATCH")
            self.assertIn("source_generation", caught.exception.message)
            other_commit = authorize_receipt(
                Path(tmp) / "commit", envelope["header"]["final_snapshot_sha256"],
                target_challenge=workspace["challenge"], revoke_commit="cd" * 32,
            )
            with self.assertRaises(mg.MigrateError) as caught:
                mg.run_cutover_import({"archive": str(bundle)}, drivers=drivers_for(workspace, other_commit))
            self.assertEqual(caught.exception.code, "GRANT_CROSS_FIELD_MISMATCH")
            self.assertIn("revoke_commit", caught.exception.message)
            spoofed = dict(record, target_challenge="different")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.run_cutover_import(
                    {"archive": str(bundle)},
                    drivers=drivers_for(workspace, receipt, receipt_record=spoofed),
                )
            self.assertEqual(caught.exception.code, "GRANT_CROSS_FIELD_MISMATCH")
            self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), before)
            # Post-127 the cutover import/authorize CLIs are open: a missing bundle or
            # grant is refused for that reason, never with the closed-gate code.
            self.assertTrue(mg.MIGRATE_CUTOVER_CLI_OPEN)
            self.assertTrue(mg.MIGRATE_AUTHORIZE_CUTOVER_CLI_OPEN)
            out, err = io.StringIO(), io.StringIO()
            self.assertEqual(mg.migrate_cli(["import", "--intent=cutover", "/nonexistent"], out=out, err=err), 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "CUTOVER_BUNDLE_REQUIRED")
            self.assertNotIn("MIGRATE_CUTOVER_NOT_YET_ENABLED", out.getvalue() + err.getvalue())
            out, err = io.StringIO(), io.StringIO()
            self.assertEqual(mg.migrate_cli(["authorize-cutover"], out=out, err=err), 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "CUTOVER_GRANT_REQUIRED")
            self.assertNotIn("MIGRATE_CUTOVER_NOT_YET_ENABLED", out.getvalue() + err.getvalue())
            # The closed-gate refusal still holds when the gates are explicitly closed.
            with mock.patch.object(mg, "MIGRATE_CUTOVER_CLI_OPEN", False), \
                    mock.patch.object(mg, "MIGRATE_AUTHORIZE_CUTOVER_CLI_OPEN", False):
                out, err = io.StringIO(), io.StringIO()
                self.assertEqual(mg.migrate_cli(["import", "--intent=cutover", "/nonexistent"], out=out, err=err), 2)
                self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_CUTOVER_NOT_YET_ENABLED")
                out, err = io.StringIO(), io.StringIO()
                self.assertEqual(mg.migrate_cli(["authorize-cutover"], out=out, err=err), 2)
                self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_CUTOVER_NOT_YET_ENABLED")
            self.assertEqual(mg.DEFAULT_DISPATCH["migrate import cutover"], mg.cutover_import_command)

    def test_dl23_manifest_flip_during_archive_read_answers_target_revoked(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace, bundle, envelope, receipt = ready_case(self, tmp)
            before = Path(workspace["manifest_path"]).read_bytes()
            real_read = mg.read_cutover_archive

            def flip(path):
                document = mf.load_manifest(Path(workspace["manifest_path"]))
                document["challenge_state"] = "REVOKED"
                Path(workspace["manifest_path"]).write_text(json.dumps(document, indent=2, sort_keys=True) + "\n")
                os.chmod(workspace["manifest_path"], 0o600)
                return real_read(path)

            with mock.patch.object(mg, "read_cutover_archive", side_effect=flip):
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.run_cutover_import({"archive": str(bundle)}, drivers=drivers_for(workspace, receipt))
            self.assertEqual(caught.exception.code, "TARGET_REVOKED")
            self.assertNotEqual(Path(workspace["manifest_path"]).read_bytes(), before)
            self.assertEqual(mf.load_manifest(Path(workspace["manifest_path"]))["challenge_state"], "REVOKED")

    def test_dl23_archive_header_key_is_anchored_through_the_import(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace, bundle, envelope, receipt = ready_case(self, tmp)
            foreign_path = Path(tmp) / "foreign.bundle"
            mg.write_bundle_archive(foreign_path, cutover_envelope(b"cutover-payload", seed=OTHER_SEED))
            before = Path(workspace["manifest_path"]).read_bytes()
            with self.assertRaises(mg.MigrateError) as caught:
                mg.run_cutover_import({"archive": str(foreign_path)}, drivers=drivers_for(workspace, receipt))
            self.assertEqual(caught.exception.code, "PUBKEY_ANCHOR_MISMATCH")
            self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), before)

    def test_dl23_foreign_key_receipt_with_a_broken_signature_is_anchored_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace, bundle, envelope, receipt = ready_case(self, tmp)
            forged = dict(receipt)
            forged["source_grant_pubkey_pem"] = public_pem(OTHER_SEED)
            forged["source_grant_key_sha256"] = fingerprint(OTHER_SEED)
            forged["signature_hex"] = "00" * 64
            authority = Path(workspace["manifest_path"]).parent

            def target_bytes():
                return {str(item.relative_to(authority)): item.read_bytes()
                        for item in sorted(authority.rglob("*")) if item.is_file()}

            before = target_bytes()
            with self.assertRaises(mg.MigrateError) as caught:
                mg.run_cutover_import({"archive": str(bundle)}, drivers=drivers_for(workspace, forged))
            self.assertEqual(caught.exception.code, "PUBKEY_ANCHOR_MISMATCH")
            self.assertEqual(target_bytes(), before)
            self.assertFalse((authority / "promotable").exists())
            self.assertNotIn("cutover_binding", mf.load_manifest(Path(workspace["manifest_path"])))
            with self.assertRaises(mg.MigrateError) as caught:
                mg.verify_cutover_grant(forged, now=ISSUED)
            self.assertEqual(caught.exception.code, "GRANT_SIGNATURE_INVALID")

    def test_dl23_missing_named_pin_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace, bundle, envelope, receipt = ready_case(self, tmp)
            document = mf.load_manifest(Path(workspace["manifest_path"]))
            document.pop("pinned_source_grant_key_sha256")
            self.assertIn("source_grant_key_sha256", document)
            self.assertIn("source_grant_key_sha256", document["target_prepare"])
            Path(workspace["manifest_path"]).write_text(json.dumps(document, indent=2, sort_keys=True) + "\n")
            os.chmod(workspace["manifest_path"], 0o600)
            with self.assertRaises(mg.MigrateError) as caught:
                mg.run_cutover_import({"archive": str(bundle)}, drivers=drivers_for(workspace, receipt))
            self.assertEqual(caught.exception.code, "PUBKEY_ANCHOR_MISMATCH")
            self.assertIn("pinned_source_grant_key_sha256", caught.exception.message)

    def test_dl23_final_verification_rejects_a_changed_binding_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            cases = (
                ("cutover_binding", {"grant_tx_id": "grant-0002"}),
                ("pinned_source_grant_key_sha256", "00" * 32),
                ("source_grant_key_sha256", "00" * 32),
            )
            for index, (key, value) in enumerate(cases):
                case_root = Path(tmp) / ("flip-%d" % index)
                case_root.mkdir()
                workspace, bundle, envelope, receipt = ready_case(self, case_root)
                real_read = mg.read_cutover_archive

                def flip(archive_path, key=key, value=value, workspace=workspace):
                    document = mf.load_manifest(Path(workspace["manifest_path"]))
                    document[key] = value
                    Path(workspace["manifest_path"]).write_text(json.dumps(document, indent=2, sort_keys=True) + "\n")
                    os.chmod(workspace["manifest_path"], 0o600)
                    return real_read(archive_path)

                with mock.patch.object(mg, "read_cutover_archive", side_effect=flip):
                    with self.assertRaises(mg.MigrateError) as caught:
                        mg.run_cutover_import({"archive": str(bundle)}, drivers=drivers_for(workspace, receipt))
                self.assertEqual(caught.exception.code, "GRANT_CROSS_FIELD_MISMATCH", key)
                self.assertIn(key, caught.exception.message)
                self.assertEqual(mf.load_manifest(Path(workspace["manifest_path"]))["challenge_state"], "PENDING")

    def test_dl23_single_revoke_commit_derivation_spans_import_and_source_revoke(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace, bundle, envelope, receipt = ready_case(self, tmp)
            secret = mg.read_revoke_secret(workspace["authority_root"])
            document = mf.load_manifest(Path(workspace["manifest_path"]))
            prepare = document["target_prepare"]
            derived = mg.derive_revoke_commit(prepare["target_id"], prepare["challenge"], secret["revoke_secret"])
            self.assertEqual(
                mg.revoke_commit_for(secret["revoke_secret"], target_id=prepare["target_id"],
                                     target_challenge=prepare["challenge"]),
                derived,
            )
            self.assertEqual(workspace["revoke_commit"], derived)
            self.assertEqual(receipt["revoke_commit"], derived)
            result = mg.run_cutover_import({"archive": str(bundle)}, drivers=drivers_for(workspace, receipt))
            self.assertTrue(result["ok"])
            record = mg.local_cross_end_record(document, envelope["header"],
                                               workspace["authority_root"], result["payload"])
            self.assertEqual(record["revoke_commit"], derived)
            revoked = mg.revoke_cutover({}, drivers={
                "manifest_path": workspace["manifest_path"],
                "authority_root": workspace["authority_root"],
                "target_id": TARGET_ID,
                "docker": workspace["docker"],
            })
            target_receipt = mg.load_revoke_receipt(revoked["receipt_path"])
            self.assertEqual(target_receipt["revoke_commit"], derived)
            self.assertEqual(mg.revoke_receipt_commit(target_receipt), derived)
            self.assertEqual(target_receipt["target_challenge"], workspace["challenge"])
            grant = {"active_grant": {"target_id": TARGET_ID,
                                      "target_challenge": workspace["challenge"],
                                      "revoke_commit": derived}}
            verified = mg.verify_revoke_receipt(target_receipt, grant)
            self.assertEqual(verified["revoke_commit"], derived)
            self.assertEqual(mf.load_manifest(Path(workspace["manifest_path"]))["challenge_state"], "REVOKED")

    def test_dl23_promotable_binding_is_persisted_and_reentrant(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace, bundle, envelope, receipt = ready_case(self, tmp)
            drivers = drivers_for(workspace, receipt, promotable_id="promotable-1")
            result = mg.run_cutover_import({"archive": str(bundle)}, drivers=drivers)
            self.assertTrue(result["ok"])
            self.assertTrue(result["wrote"])
            self.assertEqual(result["binding"]["binding"]["grant_tx_id"], "grant-0001")
            self.assertEqual(result["binding"]["binding"]["promotable_id"], "promotable-1")
            document = mf.load_manifest(Path(workspace["manifest_path"]))
            self.assertEqual(document["cutover_binding"]["promotable_id"], "promotable-1")
            self.assertEqual(document["cutover_binding"]["receipt_sha256"], mg.receipt_sha256_for(receipt))
            self.assertEqual(receipt["receipt_sha256"], mg.grant_receipt_sha256(receipt))
            again = mg.run_cutover_import({"archive": str(bundle)},
                                          drivers=drivers_for(workspace, receipt, promotable_id="promotable-1"))
            self.assertTrue(again["ok"])
            self.assertFalse(again["wrote"])
            self.assertTrue(again["binding"]["reentry"])
            self.assertEqual(mf.load_manifest(Path(workspace["manifest_path"]))["cutover_binding"],
                             document["cutover_binding"])
            conflicting = mg.run_cutover_import
            with self.assertRaises(mg.MigrateError) as caught:
                conflicting({"archive": str(bundle)},
                            drivers=drivers_for(workspace, receipt, promotable_id="promotable-2"))
            self.assertEqual(caught.exception.code, "GRANT_CONFLICT")
