"""DL-97: first-acceptance 5-tuple binding, DEP-DL-07 before verify-clone, the GC-06
stub, the writable promotable mount and one verify_clone_id for both stages."""
import io
import json
import os
import sys
import tarfile
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import ed25519_stdlib as ed25519
from deploy_local.py import manifest as mf
from deploy_local.py import migrator as mg
from deploy_local.py import tls_gateway as tg
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_cutover_authorize_and_lock as authorize_tests
import errno
import fcntl
import shutil
from unittest import mock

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




def promotable_source(root, *, anchor=True, name="source"):
    source = Path(root) / name
    source.mkdir(parents=True, exist_ok=True)
    (source / "data.txt").write_text("payload", encoding="utf-8")
    if anchor:
        (source / ".mega2-authority.json").write_text('{"deployment_id":"dep-src"}\n', encoding="utf-8")
    return source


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


# Cold-freeze evidence ported from test_cutover_authorize_and_lock (DL-36):
# authorize-cutover revalidates pre_freeze_state.json and the storage fence.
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


def write_source_authority(testcase, root):
    authority = Path(root) / "source-deploy" / "secrets" / "mega2"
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
    authorize_tests.write_cold_proof(authority, freeze_seq=2)
    docker = provision_write_authority(testcase, authority, SOURCE_DEPLOYMENT)
    return {"manifest_path": str(path), "authority_root": str(authority), "docker": docker}


def prepared_target(testcase, root):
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
        {"source_grant_key_sha256": fingerprint()},
        drivers={
            "manifest_path": str(path),
            "authority_root": str(authority),
            "target_id": TARGET_ID,
            "docker": docker,
        },
    )
    return {
        "docker": docker,
        "manifest_path": str(path),
        "authority_root": str(authority),
        "challenge": prepared["challenge"],
        "revoke_commit": prepared["revoke_commit"],
    }


def authorize_receipt(testcase, root, snapshot, *, target_challenge, revoke_commit, **overrides):
    source = write_source_authority(testcase, root)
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
        docker=source["docker"],
        now=NOW,
        lock_env={key: str(Path(root) / "lock-home") for key in ("HOME", "MEGA2_DEPLOY_DIR", "XDG_CONFIG_HOME")},
        mapping_capture=authorize_tests.quiet_mappings,
        cold_proof=lambda _state, _document: {
            "proven": True, "freeze_seq": 2, "pg": True, "redis": True, "rustfs": True, "mounts": True,
        },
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
            workspace = prepared_target(self, tmp)
            bundle, envelope = cutover_bundle(tmp)
            receipt = authorize_receipt(
                self, tmp, envelope["header"]["final_snapshot_sha256"],
                target_challenge=workspace["challenge"],
                revoke_commit=workspace["revoke_commit"],
            )
            drivers = {
                "manifest_path": workspace["manifest_path"],
                "authority_root": workspace["authority_root"],
                "docker": workspace["docker"],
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
        # DL-152: liveness runs on a started clone of this verify_clone_id, never on a stub.
        stack = CloneStack("verify-clone-fixed")
        drivers = live_drivers(stack, LeasePg(LEASE_ROWS))
        drivers["clone"] = dict(drivers["clone"], target_server_address="10.1.2.3")
        drivers.update({"events": [], "verify_clone_id": "verify-clone-fixed"})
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
            workspace = prepared_target(self, tmp)
            bundle, envelope = cutover_bundle(tmp)
            snapshot = envelope["header"]["final_snapshot_sha256"]
            receipt = authorize_receipt(
                self, tmp, snapshot,
                target_challenge=workspace["challenge"],
                revoke_commit=workspace["revoke_commit"],
            )
            drivers = {
                "manifest_path": workspace["manifest_path"],
                "authority_root": workspace["authority_root"],
                "docker": workspace["docker"],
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
                self, conflict_root, snapshot,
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
            workspace = prepared_target(self, tmp)
            bundle, envelope = cutover_bundle(tmp)
            receipt = authorize_receipt(
                self, tmp, envelope["header"]["final_snapshot_sha256"],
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
                "docker": workspace["docker"],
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
            workspace = prepared_target(self, tmp)
            bundle, envelope = cutover_bundle(tmp)
            receipt = authorize_receipt(
                self, tmp, envelope["header"]["final_snapshot_sha256"],
                target_challenge=workspace["challenge"],
                revoke_commit=workspace["revoke_commit"],
            )
            authority = Path(workspace["authority_root"])
            canonical = Path(workspace["manifest_path"])
            drivers = {
                "manifest_path": str(canonical),
                "authority_root": str(authority),
                "docker": workspace["docker"],
                "passphrase": PASSPHRASE,
                "grant_receipt": receipt,
                "now": NOW,
                "promotable_id": "promotable-a",
            }
            # The settled authority contract only admits the canonical manifest:
            # a manifest relocated away from its authority root is refused before
            # any lock or write.
            relocated_dir = Path(tmp) / "moved-manifest"
            relocated_dir.mkdir(mode=0o700)
            relocated = relocated_dir / mf.MANIFEST_NAME
            shutil.copyfile(canonical, relocated)
            os.chmod(relocated, 0o600)
            moved = dict(drivers, manifest_path=str(relocated))
            moved_before = relocated.read_bytes()
            with self.assertRaises(mg.MigrateError) as refused:
                mg.run_cutover_import({"archive": str(bundle)}, drivers=moved)
            self.assertEqual(refused.exception.code, "AUTHORITY_CONFLICT")
            self.assertEqual(relocated.read_bytes(), moved_before)
            self.assertFalse((relocated_dir / "authority.lock").exists())
            # The binding locks live under the forwarded authority root.
            handle = os.open(str(authority / "authority.lock"), os.O_RDWR | os.O_CREAT, 0o600)
            os.fchmod(handle, 0o600)
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                before = canonical.read_bytes()
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.run_cutover_import({"archive": str(bundle)}, drivers=drivers)
                self.assertEqual(caught.exception.code, "TARGET_LOCKS_BUSY")
                self.assertEqual(canonical.read_bytes(), before)
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)
                os.close(handle)
            result = mg.run_cutover_import({"archive": str(bundle)}, drivers=drivers)
            self.assertTrue(result["wrote"])
            stored = json.loads(canonical.read_text(encoding="utf-8"))["cutover_binding"]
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
                # Re-read the durable record: the next write must carry the committed authority_tx_id.
                mg.commit_target_prepared(
                    path, mf.load_manifest(path), challenge="12" * 32, target_id=TARGET_ID,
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

    def test_dl97_cutover_clis_are_open_post_127(self):
        # Post-127 every cutover CLI entry is open; only standalone `migrate cutover`
        # stays unwired.
        self.assertTrue(mg.MIGRATE_CUTOVER_CLI_OPEN)
        self.assertTrue(mg.MIGRATE_CUTOVER_EXPORT_CLI_OPEN)
        self.assertTrue(mg.MIGRATE_AUTHORIZE_CUTOVER_CLI_OPEN)
        self.assertFalse(mg.migrate_gate_state()["migrate cutover"])
        cases = (
            (["export", "--intent=cutover", "/nonexistent.tar"], "CUTOVER_BUNDLE_REQUIRED", "MIGRATE_CUTOVER_NOT_YET_ENABLED"),
            (["authorize-cutover"], "CUTOVER_GRANT_REQUIRED", "MIGRATE_CUTOVER_NOT_YET_ENABLED"),
            (["import", "--intent=cutover", "/nonexistent.tar"], "CUTOVER_BUNDLE_REQUIRED", "MIGRATE_CUTOVER_NOT_YET_ENABLED"),
            (["cutover"], "MIGRATE_ENTRY_UNWIRED", "MIGRATE_ENTRY_UNWIRED"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            private = {
                "HOME": str(Path(tmp) / "home"),
                "MEGA2_DEPLOY_DIR": str(Path(tmp) / "deploy"),
                "XDG_CONFIG_HOME": str(Path(tmp) / "xdg"),
            }
            with mock.patch.dict(os.environ, private):
                for argv, open_code, closed_code in cases:
                    out, err = io.StringIO(), io.StringIO()
                    self.assertEqual(mg.migrate_cli(argv, out=out, err=err), 2, argv)
                    observed = json.loads(err.getvalue())["error"]["code"]
                    self.assertEqual(observed, open_code, argv)
                    if open_code != closed_code:
                        self.assertNotIn(closed_code, err.getvalue(), argv)
                    self.assertEqual(out.getvalue(), "", argv)
                    with mock.patch.multiple(
                        mg,
                        MIGRATE_CUTOVER_CLI_OPEN=False,
                        MIGRATE_CUTOVER_EXPORT_CLI_OPEN=False,
                        MIGRATE_AUTHORIZE_CUTOVER_CLI_OPEN=False,
                    ):
                        closed_err = io.StringIO()
                        self.assertEqual(mg.migrate_cli(argv, out=io.StringIO(), err=closed_err), 2, argv)
                    self.assertEqual(json.loads(closed_err.getvalue())["error"]["code"], closed_code, argv)
            self.assertEqual(sorted(path.name for path in Path(tmp).iterdir()), [])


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
        # DL-16 probes the mega2 route `/api/v1/status` (the readonly suite never asks /health).
        if path in ("/api/v1/health", "/api/v1/status"):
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
        # A private-CA clone gateway: system roots refuse it, the clone CA accepts it,
        # an out-of-SAN name is a hostname mismatch, and the object Host passes through.
        if tls is False:
            return {"status": 400, "verified": False, "upstream_plaintext_count": 0}
        if header == "wrong-host.invalid":
            return {"status": wrong_host, "verified": True}
        if header == "unlisted.invalid" or request.get("server_hostname") == "unlisted.invalid":
            return {"status": 421, "verified": False, "error": tg.HOSTNAME_MISMATCH}
        if path == "/api/internal" or str(path or "").startswith("/api/internal"):
            return {"status": 404, "verified": True}
        if ca_file is None:
            return {"status": None, "verified": False, "error": tg.CERT_VERIFY_FAILED}
        return {"status": health, "verified": True, "upstream_host": header}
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

    def test_dl152_failed_probe_still_tears_down_and_compares_the_lease(self):
        class FailingFrom(CloneTransport):
            """Healthy until stage `stage` starts."""

            def __init__(self, stack, stage):
                super().__init__()
                self.stack, self.stage = stack, stage

            def __call__(self, method, url, headers, body):
                if len(self.stack.started) >= self.stage:
                    self.health = 503
                return super().__call__(method, url, headers, body)

        for stage in (1, 2):
            pg, stack = LeasePg(LEASE_ROWS), CloneStack()
            drivers = live_drivers(stack, pg)
            drivers.pop("clone")
            stack.started.clear()
            drivers["clone_transport"] = FailingFrom(stack, stage)
            with self.assertRaises(mg.MigrateError) as caught:
                mg.run_cutover_stage12(CLONE_ID, drivers=drivers)
            self.assertEqual(caught.exception.code, "VERIFY_CLONE_LIVENESS")
            self.assertEqual([item[1] for item in stack.destroyed], list(range(1, stage + 1)))
            self.assertFalse(stack.running)
            self.assertEqual(len(pg.queries), 2 * stage)

    def test_dl152_cleanup_errors_are_reported_beside_the_probe_failure(self):
        pg, stack = LeasePg(LEASE_ROWS), CloneStack()
        drivers = live_drivers(stack, pg, clone_transport=CloneTransport(health=503))
        drivers.pop("clone")

        def destroy(clone_id, compose=None):
            pg.rows = [(1, "ready", "owner-b", 9, None, 2)]
            return {"removed": False, "verify_clone_id": clone_id}

        drivers["destroy_clone"] = destroy
        with self.assertRaises(mg.MigrateError) as caught:
            mg.run_cutover_stage12(CLONE_ID, drivers=drivers)
        self.assertEqual(caught.exception.code, "VERIFY_CLONE_LIVENESS")
        self.assertIn("VERIFY_CLONE_TEARDOWN_FAILED", caught.exception.message)
        self.assertIn("OUTBOX_LEASE_CHANGED", caught.exception.message)

    def test_dl152_cutover_clis_are_open_after_dl154(self):
        # Post-127 every cutover CLI entry is open; only standalone `migrate cutover`
        # stays unwired. DL-154 opened export/authorize/import.
        self.assertTrue(mg.MIGRATE_CUTOVER_CLI_OPEN)
        self.assertTrue(mg.MIGRATE_CUTOVER_EXPORT_CLI_OPEN)
        self.assertTrue(mg.MIGRATE_AUTHORIZE_CUTOVER_CLI_OPEN)
        self.assertFalse(mg.migrate_gate_state()["migrate cutover"])
        cases = (
            (["export", "--intent=cutover", "/nonexistent.tar"], "CUTOVER_BUNDLE_REQUIRED", "MIGRATE_CUTOVER_NOT_YET_ENABLED"),
            (["authorize-cutover"], "CUTOVER_GRANT_REQUIRED", "MIGRATE_CUTOVER_NOT_YET_ENABLED"),
            (["import", "--intent=cutover", "/nonexistent.tar"], "CUTOVER_BUNDLE_REQUIRED", "MIGRATE_CUTOVER_NOT_YET_ENABLED"),
            (["cutover"], "MIGRATE_ENTRY_UNWIRED", "MIGRATE_ENTRY_UNWIRED"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            private = {
                "HOME": str(Path(tmp) / "home"),
                "MEGA2_DEPLOY_DIR": str(Path(tmp) / "deploy"),
                "XDG_CONFIG_HOME": str(Path(tmp) / "xdg"),
            }
            with mock.patch.dict(os.environ, private):
                for argv, open_code, closed_code in cases:
                    out, err = io.StringIO(), io.StringIO()
                    self.assertEqual(mg.migrate_cli(argv, out=out, err=err), 2, argv)
                    observed = json.loads(err.getvalue())["error"]["code"]
                    self.assertEqual(observed, open_code, argv)
                    if open_code != closed_code:
                        self.assertNotIn(closed_code, err.getvalue(), argv)
                    self.assertEqual(out.getvalue(), "", argv)
                    with mock.patch.multiple(
                        mg,
                        MIGRATE_CUTOVER_CLI_OPEN=False,
                        MIGRATE_CUTOVER_EXPORT_CLI_OPEN=False,
                        MIGRATE_AUTHORIZE_CUTOVER_CLI_OPEN=False,
                    ):
                        closed_err = io.StringIO()
                        self.assertEqual(mg.migrate_cli(argv, out=io.StringIO(), err=closed_err), 2, argv)
                    self.assertEqual(json.loads(closed_err.getvalue())["error"]["code"], closed_code, argv)
            self.assertEqual(sorted(path.name for path in Path(tmp).iterdir()), [])



OFFICIAL = "mega2.example.test"


def payload_tar(*, bound=False, anchor=True):
    members = {"data.txt": b"cutover-data", "nested/more.txt": b"more"}
    if anchor:
        members[".mega2-authority.json"] = b'{"deployment_id":"dep-src"}\n'
    if bound:
        members["pg-physical-identity.json"] = b"{}"
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        for name, body in sorted(members.items()):
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(body), 0o600
            archive.addfile(info, io.BytesIO(body))
    return stream.getvalue()


class TagDocker:
    def __init__(self):
        self.calls = []

    def run(self, *argv):
        self.calls.append(list(argv))
        return 0, "", ""


class CutoverImportCase:
    """A prepared target, a signed grant and an encrypted cutover archive."""

    def __init__(self, testcase, root, schema=False, **payload):
        self.workspace = prepared_target(testcase, root)
        self.path = Path(self.workspace["manifest_path"])
        self.authority = Path(self.workspace["authority_root"])
        if schema:
            legacy = self.state()
            document = mf.new_manifest(legacy["deployment_id"], "mega2", str(self.authority),
                                       generation=legacy["generation"], challenge_state=legacy["challenge_state"])
            document.update({key: value for key, value in legacy.items() if key != "manifest_version"})
            mf.sync_manifest_durable(self.path, document)
        self.bundle, envelope = cutover_bundle(root, payload_tar(**payload))
        self.receipt = authorize_receipt(
            testcase, root, envelope["header"]["final_snapshot_sha256"],
            target_challenge=self.workspace["challenge"], revoke_commit=self.workspace["revoke_commit"])
        self.active = Path(root) / "active"
        self.active.mkdir()
        self.stack, self.workers, self.rebinds = CloneStack(), [], []
        # The clone is told which promotable it must serve; the double reads the bound id.
        start = self.stack.start_clone

        def start_clone(compose):
            self.stack.promotable_id = self.state()["cutover_binding"]["promotable_id"]
            return start(compose)

        self.tags = TagDocker()
        self.workspace["docker"].inner = self.tags
        self.drivers = {
            "manifest_path": str(self.path), "authority_root": str(self.authority),
            "docker": self.workspace["docker"], "passphrase": PASSPHRASE, "grant_receipt": self.receipt,
            "now": NOW, "services": {"mega2": "sha256:" + "a" * 64}, "authority_seed": b"t" * 32,
            "outbox_starter": lambda: self.workers.append("outbox") or "outbox",
            "outbox_probe": lambda: "outbox" in self.workers,
            "nginx_starter": lambda: self.workers.append("nginx") or "nginx",
            "pg": IdlePg(), "start_clone": start_clone, "destroy_clone": self.stack.destroy_clone,
            "clone_transport": CloneTransport(), "gateway_connector": gateway_connector(),
            "official_address": OFFICIAL, "active_root": str(self.active), "rebind": self.rebind,
        }

    def rebind(self, address):
        self.rebinds.append(address)
        return {"required": False}

    def official_rebind(self, address):
        self.rebinds.append(address)
        return {"required": True, "rebound": True, "target_server_address": address, "document": {"rebound": True}}

    def state(self):
        return mf.load_manifest(self.path)

    def run(self, extra=(), **override):
        out, err = io.StringIO(), io.StringIO()
        drivers = dict(self.drivers, **override)
        drivers = {key: value for key, value in drivers.items() if value is not None}
        rc = mg.migrate_cli(["import", "--intent=cutover", str(self.bundle), *extra], out=out, err=err,
                            drivers=drivers)
        return rc, json.loads(out.getvalue() if rc == 0 else err.getvalue())


class IdlePg:
    """An outbox whose rows are pending and unleased."""

    def __init__(self):
        self.queries = []

    def query(self, sql, params=()):
        self.queries.append(sql)
        return [(1, "pending", None, 0, None, 0)]


class CutoverImportOrchestrationTests(unittest.TestCase):
    """The shipped import handler, from PENDING to `cutover_committed`."""

    def test_dl97_import_takes_a_pending_target_to_cutover_committed(self):
        with tempfile.TemporaryDirectory() as tmp:
            case = CutoverImportCase(self, tmp)
            rc, result = case.run()
            self.assertEqual(rc, 0, result)
            state = case.state()
            self.assertEqual(state["challenge_state"], "cutover_committed")
            self.assertEqual(state["generation"], 3)
            self.assertTrue(state["outbox_active"])
            self.assertEqual([item[1] for item in case.stack.destroyed], [1, 2])
            self.assertEqual(case.rebinds, [OFFICIAL])
            self.assertEqual(case.workers, ["outbox", "nginx"])
            payload = Path(state["active_payload_root"])
            self.assertEqual((payload / "data.txt").read_bytes(), b"cutover-data")
            self.assertEqual((payload / "nested" / "more.txt").read_bytes(), b"more")
            self.assertFalse((payload / ".mega2-authority.json").exists())
            self.assertFalse((case.authority / mg.REVOKE_SECRET_NAME).exists())
            self.assertRegex(state["cutover_binding"]["promotable_id"], r"^promotable-[0-9a-f]{16}$")
            signed = json.loads((case.authority / ".mega2-authority.json").read_text(encoding="utf-8"))
            self.assertEqual((signed["deployment_id"], signed["generation"]), ("dep-tgt", 3))

    def test_dl97_missing_drivers_refuse_before_any_write(self):
        for name in ("pg", "start_clone", "destroy_clone", "official_address", "rebind", "active_root"):
            with tempfile.TemporaryDirectory() as tmp:
                case = CutoverImportCase(self, tmp)
                before = case.path.read_bytes()
                listing = sorted(item.name for item in case.authority.iterdir())
                rc, result = case.run(**{name: None})
                self.assertEqual((rc, result["error"]["code"]), (2, "CUTOVER_DRIVERS_REQUIRED"), name)
                self.assertIn(name, result["error"]["message"])
                self.assertEqual(case.path.read_bytes(), before, name)
                self.assertEqual(sorted(item.name for item in case.authority.iterdir()), listing, name)
                self.assertEqual(case.tags.calls, [], name)

    def test_dl97_bound_archive_without_rebind_support_refuses_from_pending(self):
        with tempfile.TemporaryDirectory() as tmp:
            case = CutoverImportCase(self, tmp, bound=True)
            before = case.path.read_bytes()
            rc, result = case.run(identity_rebind_support=False)
            self.assertEqual((rc, result["error"]["code"]), (2, "MEGA2_IDENTITY_REBIND_UNSUPPORTED"))
            self.assertEqual(case.path.read_bytes(), before)
            self.assertEqual(case.stack.started, [])
            listing = sorted(item.name for item in case.authority.iterdir())
            rc, result = case.run(identity_rebind_support=True)
            self.assertEqual((rc, result["error"]["code"]), (2, "TARGET_SERVER_ADDRESS_REQUIRED"))
            self.assertEqual(case.path.read_bytes(), before)
            self.assertEqual((case.stack.started, case.rebinds), ([], []))
            self.assertEqual(sorted(item.name for item in case.authority.iterdir() if item.name != mg.CUTOVER_ATTEMPT_LOCK_NAME),
                             [name for name in listing if name != mg.CUTOVER_ATTEMPT_LOCK_NAME])

    def test_dl97_bound_archive_checks_the_address_before_the_first_clone(self):
        with tempfile.TemporaryDirectory() as tmp:
            case = CutoverImportCase(self, tmp, bound=True)
            order, composes = [], []
            real_stub, real_start = mg.gc06_rebind_stub, case.drivers["start_clone"]

            def stub(**kwargs):
                order.append("gc06")
                self.assertIsNone(case.state().get("cutover_binding"))
                return real_stub(**kwargs)

            def start(compose):
                order.append("clone-%d" % compose["stage"])
                composes.append(compose)
                return real_start(compose)

            with mock.patch.object(mg, "gc06_rebind_stub", stub):
                rc, result = case.run(["--target-server-address", "10.1.2.3"], identity_rebind_support=True,
                                      start_clone=start, rebind=case.official_rebind)
            self.assertEqual(rc, 0, result)
            self.assertEqual(order, ["gc06", "clone-1", "clone-2"])
            self.assertEqual(result["gc06"]["target_server_address"], "10.1.2.3")
            for compose in composes:
                for service in compose["services"].values():
                    self.assertEqual(service["environment"]["MEGA2_TARGET_SERVER_ADDRESS"], "10.1.2.3")

    def test_dl98_bound_archive_needs_official_address_evidence_on_every_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            case = CutoverImportCase(self, tmp, bound=True)
            supplied = {"identity_rebind_support": True, "target_server_address": "10.1.2.3"}
            for _attempt in range(2):
                rc, result = case.run(**supplied)
                self.assertEqual((rc, result["error"]["code"]), (2, "OFFICIAL_REBIND_MISSING"))
                state = case.state()
                self.assertEqual(state["challenge_state"], "committing")
                self.assertFalse(state.get("promotable_active"))
                self.assertEqual((case.workers, case.tags.calls), ([], []))
            rc, result = case.run(rebind=case.official_rebind, **supplied)
            self.assertEqual(rc, 0, result)
            self.assertEqual(case.state()["official_address"], OFFICIAL)
            self.assertEqual(case.workers, ["outbox", "nginx"])

    def test_dl97_overlapping_attempts_never_share_one_promotable(self):
        with tempfile.TemporaryDirectory() as tmp:
            case = CutoverImportCase(self, tmp)
            overlaps = []
            real_start = case.drivers["start_clone"]

            def start(compose):
                tree = mg.cutover_promotable_root(case.authority, case.state()["cutover_binding"]["promotable_id"])
                inode = tree.stat().st_ino
                overlaps.append(case.run()[1]["error"]["code"])
                self.assertEqual(tree.stat().st_ino, inode)
                self.assertEqual([item.read_bytes() for item in tree.rglob("data.txt")], [b"cutover-data"])
                return real_start(compose)

            rc, result = case.run(start_clone=start)
            self.assertEqual(rc, 0, result)
            self.assertEqual(overlaps, ["CUTOVER_ATTEMPT_ACTIVE"] * 2)
            self.assertEqual(case.state()["challenge_state"], "cutover_committed")

    def test_dl97_an_attempt_that_waited_out_another_one_starts_over(self):
        with tempfile.TemporaryDirectory() as tmp:
            case = CutoverImportCase(self, tmp)
            real_finish, finished = mg.resolve_cutover_finish, []

            def finish(document, drivers):
                if not finished:
                    finished.append(True)
                    self.assertEqual(case.run()[0], 0)
                    finished.append((case.path.read_bytes(), len(case.stack.started)))
                return real_finish(document, drivers)

            with mock.patch.object(mg, "resolve_cutover_finish", finish):
                rc, result = case.run()
            self.assertEqual((rc, result["error"]["code"]), (2, "GRANT_CROSS_FIELD_MISMATCH"))
            self.assertEqual((case.path.read_bytes(), len(case.stack.started)), finished[1])

    def test_dl54_import_reconciles_its_own_interrupted_directory_sync(self):
        for schema in (False, True):
            for boundary in ("PENDING", "committing"):
                with self.subTest(schema=schema, boundary=boundary), tempfile.TemporaryDirectory() as tmp:
                    case = CutoverImportCase(self, tmp, schema=schema)

                    def failing(_directory):
                        state = case.state()
                        if state["challenge_state"] == boundary and state.get("cutover_binding"):
                            raise OSError("directory sync failed")

                    rc, result = case.run(dir_sync=failing)
                    self.assertEqual(rc, 2)
                    self.assertTrue(mf.pending_sync(case.path), result)
                    self.assertEqual(case.state()["challenge_state"], boundary)
                    self.assertTrue((case.authority / mg.REVOKE_SECRET_NAME).is_file())
                    stopped = case.path.read_bytes()
                    fields = {key: case.receipt[key] for key in mg.CUTOVER_GRANT_FIELDS}
                    other = mg.sign_cutover_grant(SEED, dict(fields, grant_tx_id="grant-0002"))
                    late = EXPIRES + timedelta(days=1)
                    rc, result = case.run(now=late, grant_receipt=other)
                    self.assertEqual((rc, result["error"]["code"]), (2, "GRANT_CONFLICT"))
                    self.assertTrue(mf.pending_sync(case.path))
                    self.assertEqual(case.path.read_bytes(), stopped)
                    rc, result = case.run(now=late, dir_sync=failing)
                    self.assertEqual((rc, result["error"]["code"]), (2, "STAGE3_SYNC_PENDING"))
                    rc, result = case.run(now=late)
                    if boundary == "PENDING":
                        # Only a grant used in time reaches committing; the sync itself is finished.
                        self.assertEqual((rc, result["error"]["code"]), (2, "GRANT_EXPIRED"))
                        self.assertFalse(mf.pending_sync(case.path))
                        rc, result = case.run()
                    self.assertEqual(rc, 0, result)
                    self.assertEqual(case.state()["challenge_state"], "cutover_committed")

    def test_dl154_public_import_inspects_docker_and_reads_the_target_pins(self):
        with tempfile.TemporaryDirectory() as tmp:
            case = CutoverImportCase(self, tmp)
            document = case.state()
            document["pinned_images"] = {"mega2": {"image_id": "sha256:" + "a" * 64, "image_ref": "mega2:1"}}
            case.path.write_text(json.dumps(document), encoding="utf-8")
            (case.authority / "deploy-local.compose.yml").write_text("services: {}\n", encoding="utf-8")
            secret, grant = Path(tmp) / "pass", Path(tmp) / "grant.json"
            secret.write_bytes(PASSPHRASE)
            secret.chmod(0o600)
            grant.write_text(json.dumps(case.receipt), encoding="utf-8")
            before = case.path.read_bytes()
            argv = ["import", "--intent=cutover", str(case.bundle), "--passphrase-file", str(secret),
                    "--grant-receipt", str(grant)]
            paths = {"manifest_path": str(case.path), "authority_root": str(case.authority), "now": NOW}

            def refuse(client):
                err = io.StringIO()
                with mock.patch.object(mf, "DockerClient", lambda *args, **kwargs: client):
                    self.assertEqual(mg.migrate_cli(argv, out=io.StringIO(), err=err, drivers=dict(paths)), 2)
                return json.loads(err.getvalue())["error"]

            error = refuse(case.workspace["docker"])
            self.assertEqual(error["code"], "CUTOVER_DRIVERS_REQUIRED")
            self.assertIn("pg, start_clone, destroy_clone, official_address, rebind, active_root", error["message"])

            class Down:
                def run(self, *_args):
                    raise mf.AuthorityError("DAEMON_UNREACHABLE", "Docker daemon is unreachable")

            self.assertEqual(refuse(Down())["code"], "DAEMON_UNREACHABLE")
            self.assertEqual(case.path.read_bytes(), before)

    def test_dl154_target_pins_resolve_to_local_image_ids_only(self):
        image, digest = "sha256:" + "a" * 64, "sha256:" + "d" * 64

        class Engine:
            def __init__(self, answer):
                self.answer, self.calls = answer, []

            def run(self, *argv):
                self.calls.append(list(argv))
                return self.answer

        for entry in ({"image_id": image, "image_ref": "mega2:1"}, {"id": image, "image": "mega2:1"}, image):
            engine = Engine((1, "", "unused"))
            self.assertEqual(mg.target_service_images({"pinned_images": {"mega2": entry}}, engine), {"mega2": image})
            self.assertEqual(engine.calls, [])
        for entry in ("repo/mega2@" + digest, {"image": "repo/mega2@" + digest, "digest": digest}):
            engine = Engine((0, image + "\n", ""))
            self.assertEqual(mg.target_service_images({"pinned_images": {"mega2": entry}}, engine), {"mega2": image})
            self.assertEqual(engine.calls, [["image", "inspect", "--format", "{{.Id}}", "repo/mega2@" + digest]])
        for entry, answer in (("mega2:latest", (0, image, "")), ({"image": "mega2:1", "digest": digest}, (0, image, "")),
                              ("repo/mega2@" + digest, (1, "", "No such image")), ("repo/mega2@" + digest, (0, "", ""))):
            with self.assertRaises(mg.MigrateError) as caught:
                mg.target_service_images({"pinned_images": {"mega2": entry}}, Engine(answer))
            self.assertEqual(caught.exception.code, "PIN_SERVICES_REQUIRED", entry)

    def test_dl97_target_server_address_is_a_cutover_import_option(self):
        parsed = mg.parse_migrate_args(["import", "--intent=cutover", "a", "--target-server-address=10.1.2.3"])
        self.assertEqual(parsed["target_server_address"], "10.1.2.3")
        for argv in (["import", "--intent=drill", "a", "--target-server-address", "10.1.2.3"],
                     ["export", "--intent=cutover", "a", "--target-server-address", "10.1.2.3"]):
            with self.assertRaises(mg.MigrateError) as caught:
                mg.parse_migrate_args(argv)
            self.assertEqual(caught.exception.code, "UNKNOWN_ARGUMENT")

    def test_dl96_receipt_of_this_target_blocks_the_import(self):
        with tempfile.TemporaryDirectory() as tmp:
            case = CutoverImportCase(self, tmp)
            (case.authority / mg.REVOKE_RECEIPT_NAME).write_text("{}", encoding="utf-8")
            before = case.path.read_bytes()
            rc, result = case.run()
            self.assertEqual((rc, result["error"]["code"]), (2, "TARGET_REVOKE_INCOMPLETE"))
            self.assertEqual(case.path.read_bytes(), before)

    def test_dl54_interrupted_import_resumes_after_expiry_with_the_bound_grant_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            case = CutoverImportCase(self, tmp)

            def broken(_address):
                raise mg.MigrateError("REBIND_DOWN", "the rebind container stopped")

            rc, result = case.run(rebind=broken)
            self.assertEqual((rc, result["error"]["code"]), (2, "REBIND_DOWN"))
            stopped = case.state()
            self.assertEqual(stopped["challenge_state"], "committing")
            late = EXPIRES + timedelta(days=1)
            other = dict(case.receipt)
            other["grant_tx_id"] = "grant-0002"
            other = mg.sign_cutover_grant(SEED, {key: other[key] for key in mg.CUTOVER_GRANT_FIELDS})
            rc, result = case.run(now=late, grant_receipt=other)
            self.assertEqual((rc, result["error"]["code"]), (2, "GRANT_CONFLICT"))
            self.assertEqual(case.state(), stopped)
            started = len(case.stack.started)
            rc, result = case.run(now=late)
            self.assertEqual(rc, 0, result)
            self.assertTrue(result["stage3"]["ttl_exempt"])
            self.assertEqual(len(case.stack.started), started)
            self.assertEqual(case.state()["challenge_state"], "cutover_committed")

    def test_dl54_pending_import_keeps_the_expiry_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            case = CutoverImportCase(self, tmp)
            before = case.path.read_bytes()
            rc, result = case.run(now=EXPIRES + timedelta(days=1))
            self.assertEqual((rc, result["error"]["code"]), (2, "GRANT_EXPIRED"))
            self.assertEqual(case.path.read_bytes(), before)

    def test_dl97_failed_stage_retries_with_the_persisted_promotable_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            case = CutoverImportCase(self, tmp)
            rc, result = case.run(clone_transport=CloneTransport(health=503))
            self.assertEqual((rc, result["error"]["code"]), (2, "VERIFY_CLONE_LIVENESS"))
            stopped = case.state()
            self.assertEqual(stopped["challenge_state"], "PENDING")
            self.assertTrue((case.authority / mg.REVOKE_SECRET_NAME).is_file())
            rc, result = case.run()
            self.assertEqual(rc, 0, result)
            self.assertEqual(case.state()["cutover_binding"], stopped["cutover_binding"])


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
