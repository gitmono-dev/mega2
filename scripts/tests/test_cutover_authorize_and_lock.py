"""Wave 5D Part 2: DL-36 authorize-cutover receipt, durability and cross-root lock."""
import copy
import datetime
import fcntl
import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

_SCRIPTS = Path(__file__).resolve().parents[1]
_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_SCRIPTS))
from deploy_local.py import backup_restore as br
from deploy_local.py import ed25519_stdlib as ed25519
from deploy_local.py import manifest as mf
from deploy_local.py import migrator as mg
from deploy_local.py import updater as upd
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_migrate_phase1_freeze_and_dump as freeze_tests
import test_migrate_phase1_pg_drain_and_dump as drain_tests
import test_migrate_export_crypto_and_drill as pg_tests
import test_migrate_storage_probes_and_salted_probe as store_tests

SCRIPT = _ROOT / "deploy-local.sh"
SEED = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
SNAPSHOT = hashlib.sha256(b"snapshot").hexdigest()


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


def stopped_service(service, tx_id):
    return {
        "service": service, "existed": True, "cid": "cid-%s" % service, "image_ref": "%s:latest" % service,
        "image_id": "sha256:%s" % service, "repo_digests": ["%s@sha256:%s" % (service, service)],
        "rollback_tag": mg.freeze_rollback_tag(tx_id, service), "rendered_compose_sha256": "0" * 64,
        "was_running": True, "restart_policy": "no", "max_retry_count": 0,
    }


def frozen_mount(root):
    """The real directory that stands for the frozen data mount of `root`."""
    return Path(str(root)).parent / (Path(str(root)).name + "-data")


def frozen_pg(**overrides):
    return pg_tests.D66FakeStatsPg(("mega2",), **overrides)


def frozen_source_drivers(root, **overrides):
    """Drivers of the real DL-66 and DL-119 probes for one frozen source."""
    pg = overrides.pop("pg", None) or frozen_pg()
    unrelated = pg_tests.FreshUnrelatedFactory()
    external = pg_tests.probe_kwargs(pg, unrelated)
    external.pop("managed_dbs")
    drivers = {
        "external_pg": external,
        "redis": store_tests.FakeKvStore({mg.STORAGE_SENTINEL_KEY: "W"}),
        "rustfs": store_tests.FakeObjectStore({mg.STORAGE_SENTINEL_KEY: "W"}),
        "open_fn": store_tests.refuse_erofs,
        "statvfs": store_tests.st_rdonly_statvfs,
    }
    drivers.update(overrides)
    return drivers


def write_cold_proof(root, *, freeze_seq=2, tx_id="freeze-tx-1", project="mega2", **overrides):
    """Persist the evidence of one freeze by running the real Stage 3 and source probes."""
    mount = frozen_mount(root)
    mount.mkdir(exist_ok=True)
    (mount / ".mega2-frozen-sentinel").write_text("W", encoding="utf-8")
    (mount / "PG_VERSION").write_text("18\n", encoding="utf-8")
    manifest = {
        "external_pg": {"lock_state": pg_lock_state()},
        "mount_groups": {"data": {"mount": str(mount), "mount_point": str(mount)}},
        "binds": [],
        "ports": {},
    }
    services = freeze_services()
    services.update({name: stopped_service(name, tx_id) for name in ("redis", "rustfs")})
    document = mg.build_pre_freeze_state(
        tx_id=tx_id, project=project, freeze_seq=freeze_seq,
        services=services, freeze_manifest=manifest,
    )
    document["stage"] = "stage2"
    document["stage1"] = {"complete": True}
    document["stage2"] = {"complete": True, "detail": {"redis": True, "rustfs": True}}
    # Export stamps the fence identity; the settled residual-fence check only
    # treats a pre-freeze record as owned when op/project/authority_root match.
    document["op"] = "migrate_export"
    document["authority_root"] = str(root)
    mg.write_pre_freeze_state(root, document)
    fstab = mount.parent / (mount.name + ".fstab")
    fstab.write_text("UUID=A %s ext4 ro 0 2\n" % mount, encoding="utf-8")
    mg.run_stage3(
        authority_root=root, document=document, systemd=False, fstab_path=str(fstab),
        statvfs=store_tests.st_rdonly_statvfs, frozen_sources=frozen_source_drivers(root, **overrides),
    )
    return document


def quiet_mappings():
    """A complete capture of a host whose processes map nothing under the source."""
    return {"lsof": "p42\nftxt\na \ntREG\nn/usr/lib/dyld\n"}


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
    """A reachable daemon with clean listings but no mega2-auth anchors."""

    def run(self, *args):
        args = tuple(args[0]) if len(args) == 1 and isinstance(args[0], (list, tuple)) else tuple(args)
        if args[:1] in (("images",), ("ps",)) or args[:2] in (("image", "ls"), ("container", "ls"), ("volume", "ls")):
            return 0, "", ""
        return 1, "", "No such object"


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


_FAKE_ANCHOR_DOCKER = r'''#!/usr/bin/env python3
import json, os, sys
argv = sys.argv[1:]
spec = json.loads(open(os.environ["MEGA2_FAKE_ANCHOR_SPEC"], encoding="utf-8").read())
name = spec["name"]
with open(spec["log"], "a", encoding="utf-8") as log:
    log.write(" ".join(argv) + "\n")
if argv[:1] == ["inspect"] and argv[-1:] == [name]:
    print(json.dumps([{
        "Id": "a" * 64,
        "Config": {"Labels": spec["labels"]},
        "State": {"Running": True},
        "HostConfig": {"RestartPolicy": {"Name": "always"}},
        "Mounts": [{"Type": "volume", "Name": name, "Destination": spec["pin"], "RW": False}],
    }]))
    raise SystemExit(0)
if argv[:2] == ["volume", "inspect"] and argv[-1:] == [name]:
    print(json.dumps([{"Name": name, "Labels": spec["labels"]}]))
    raise SystemExit(0)
if argv[:1] in (["images"], ["ps"]) or argv[:2] in (["image", "ls"], ["container", "ls"], ["volume", "ls"]):
    raise SystemExit(0)
sys.stderr.write("Error: No such object: %s\n" % (argv[-1] if argv else ""))
raise SystemExit(1)
'''


def install_fake_anchor_docker(bindir, authority_root, deployment_id="dep-0001", project="mega2"):
    """A `docker` executable for subprocess paths: label-anchored, never the host daemon."""
    bindir = Path(bindir)
    bindir.mkdir(parents=True, exist_ok=True)
    spec = bindir / "anchor-spec.json"
    spec.write_text(json.dumps({
        "name": mf.AUTH_NAME_PREFIX + project,
        "labels": mf.expected_labels(project, deployment_id, str(authority_root)),
        "pin": mf.PIN_MOUNT_TARGET,
        "log": str(bindir / "docker-calls.log"),
    }), encoding="utf-8")
    script = bindir / "docker"
    script.write_text(_FAKE_ANCHOR_DOCKER, encoding="utf-8")
    os.chmod(script, 0o755)
    return {"bindir": str(bindir), "spec": str(spec), "log": bindir / "docker-calls.log"}


def AnchorDocker(root, deployment_id="dep-0001", project="mega2", inner=None):
    """Label-anchored evidence for `root` (the test's local record must exist)."""
    return AnchoredAuthorityDocker(root, deployment_id, project=project, inner=inner)


class D36AuthorizeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        os.chmod(self.root, 0o700)
        self.authority = self.root / "authority"
        self.manifest = write_frozen_manifest(self.authority)
        write_cold_proof(self.authority)
        self.docker = provision_write_authority(self, self.authority, "dep-0001")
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
        arguments.setdefault("mapping_capture", quiet_mappings)
        arguments.setdefault("cold_proof", lambda _state, _document: {
            "proven": True, "freeze_seq": 2, "pg": True, "redis": True, "rustfs": True, "mounts": True,
        })
        arguments.update(overrides)
        return mg.authorize_cutover(**arguments)

    def test_dl36_read_only_authority_inspection_writes_nothing(self):
        before = disk_snapshot(self.authority)
        info = mf.inspect_local_write_authority(
            self.manifest, "migrate_authorize_cutover", read_only=True, authority_root=self.authority,
            docker=self.docker,
        )
        self.assertTrue(info["allowed"])
        self.assertTrue(info["read_only"])
        self.assertEqual(info["op"], "migrate_authorize_cutover")
        self.assertEqual(disk_snapshot(self.authority), before)
        clean_root = self.root / "clean-root" / "secrets" / "mega2"
        clean = write_frozen_manifest(clean_root, challenge_state="clean")
        clean_docker = provision_write_authority(self, clean_root, "dep-0001")
        refused = mf.inspect_local_write_authority(
            clean, "migrate_authorize_cutover", read_only=True, authority_root=clean_root,
            docker=clean_docker,
        )
        self.assertFalse(refused["allowed"])
        self.assertEqual(refused["error"]["code"], "AUTHORITY_STATE_BLOCKED")
        with self.assertRaises(mf.AuthorityError) as caught:
            mf.inspect_local_write_authority(self.manifest, "migrate_authorize_cutover", read_only=False)
        self.assertEqual(caught.exception.code, "READ_ONLY_REQUIRED")
        # R2F admits compact legacy `manifest_version: 1` records; a schema
        # manifest that omits its authority_root is still corrupt.
        with self.assertRaises(mf.AuthorityError):
            mf.validate_manifest({
                "schema_version": mf.SCHEMA_VERSION,
                "deployment_id": "d",
                "project": "mega2",
                "challenge_state": "clean",
            })

    def test_dl36_authorize_refuses_non_frozen_and_missing_anchors(self):
        install_grant_key(self.authority)
        clean_root = self.root / "clean-auth" / "secrets" / "mega2"
        clean = write_frozen_manifest(clean_root, challenge_state="clean")
        write_cold_proof(clean_root)
        install_grant_key(clean_root)
        clean_docker = provision_write_authority(self, clean_root, "dep-0001")
        with self.assertRaises(mg.MigrateError) as caught:
            self.authorize(manifest_path=clean, authority_root=clean_root, docker=clean_docker)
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
        # The manifest CLI shells out to `docker`; give it the anchored fake, never the host daemon.
        fake = install_fake_anchor_docker(self.root / "inspect-bin", self.authority)
        env = {
            "PATH": fake["bindir"] + os.pathsep + "/usr/bin:/bin",
            "MEGA2_FAKE_ANCHOR_SPEC": fake["spec"],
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
        self.assertTrue(fake["log"].is_file(), "the manifest CLI must reach the fake docker on PATH")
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
        self.docker = provision_write_authority(self, grant_root, "dep-0001")
        self.authorize(manifest_path=self.manifest, authority_root=grant_root)
        for op in ("deploy", "start", "rebuild", "backup", "restore", "update", "migrate_export"):
            info = mf.inspect_local_write_authority(
                self.manifest, op, read_only=True, authority_root=grant_root, docker=self.docker,
            )
            self.assertFalse(info["allowed"], op)
            self.assertIn(info["error"]["code"], ("AUTHORITY_STATE_BLOCKED", "RESIDUAL_FENCE_STATE", "WRITE_AUTHORITY_FENCED"))
        saved_freeze = (grant_root / mg.FREEZE_STATE_NAME).read_bytes()
        saved_fence = (grant_root / mg.STORAGE_FENCE_VERIFIED_NAME).read_bytes()
        (grant_root / mg.FREEZE_STATE_NAME).unlink()
        (grant_root / mg.STORAGE_FENCE_VERIFIED_NAME).unlink()
        try:
            locked = mf.inspect_local_write_authority(
                self.manifest, "deploy", read_only=True, authority_root=grant_root, docker=self.docker,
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
                br.preflight_gate(other_manifest, other, docker=AnchorDocker(other, "dep-other"))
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

    def test_dl36_authorize_cutover_cli_is_open_post_127(self):
        self.assertTrue(mg.migrate_gate_state()["migrate authorize-cutover"])
        self.assertIsNone(mg.migrate_gate_refusal_code("migrate authorize-cutover"))
        out = io.StringIO()
        err = io.StringIO()
        code = mg.migrate_cli(["authorize-cutover"], out=out, err=err)
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "CUTOVER_GRANT_REQUIRED")
        self.assertNotIn("MIGRATE_CUTOVER_NOT_YET_ENABLED", err.getvalue())
        self.assertNotIn("show-grant-pubkey", err.getvalue())
        self.assertEqual(out.getvalue(), "")
        with mock.patch.object(mg, "MIGRATE_AUTHORIZE_CUTOVER_CLI_OPEN", False):
            closed_out = io.StringIO()
            closed_err = io.StringIO()
            closed = mg.migrate_cli(["authorize-cutover"], out=closed_out, err=closed_err)
            self.assertFalse(mg.migrate_gate_state()["migrate authorize-cutover"])
        self.assertEqual(closed, 2)
        self.assertEqual(json.loads(closed_err.getvalue())["error"]["code"], "MIGRATE_CUTOVER_NOT_YET_ENABLED")
        self.assertEqual(closed_out.getvalue(), "")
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
            env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL,
        )
        self.assertEqual(ran.returncode, 2, ran.stdout + ran.stderr)
        self.assertIn("CUTOVER_GRANT_REQUIRED", ran.stdout + ran.stderr)
        self.assertNotIn("MIGRATE_CUTOVER_NOT_YET_ENABLED", ran.stdout + ran.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", ran.stdout + ran.stderr)
        self.assertEqual(sorted(path.name for path in Path(env["HOME"]).iterdir()), [])
        self.assertTrue(callable(mg.show_grant_pubkey))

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
        self.docker = provision_write_authority(self, grant_root, "dep-0001")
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


class D146GrantKeyAndProofTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        os.chmod(self.root, 0o700)
        self.authority = self.root / "authority"
        self.manifest = write_frozen_manifest(self.authority)
        write_cold_proof(self.authority)
        self.docker = provision_write_authority(self, self.authority, "dep-0001")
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
        arguments.setdefault("mapping_capture", quiet_mappings)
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

    def test_dl71_show_grant_pubkey_command_respects_env_project_and_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            deploy = Path(tmp) / "deploy"
            explicit_root = Path(tmp) / "explicit" / "custom-proj"
            env_explicit = {
                "HOME": tmp,
                "XDG_CONFIG_HOME": str(Path(tmp) / "xdg"),
                "MEGA2_DEPLOY_DIR": str(deploy),
                "MEGA2_PROJECT": "custom-proj",
                "MEGA2_AUTHORITY_ROOT": str(explicit_root),
            }
            out = io.StringIO()
            err = io.StringIO()
            code = mg.show_grant_pubkey_command({"dry_run": True}, drivers={"env": env_explicit}, out=out, err=err)
            self.assertEqual(code, 0, err.getvalue())
            payload = json.loads(out.getvalue())
            self.assertEqual(Path(payload["key_path"]).resolve(), mg.grant_key_path(explicit_root).resolve())
            self.assertFalse(explicit_root.exists())

            derived_root = deploy / "secrets" / "env-proj"
            env_derived = {
                "HOME": tmp,
                "XDG_CONFIG_HOME": str(Path(tmp) / "xdg"),
                "MEGA2_DEPLOY_DIR": str(deploy),
                "MEGA2_PROJECT": "env-proj",
            }
            out = io.StringIO()
            err = io.StringIO()
            code = mg.show_grant_pubkey_command({"dry_run": True}, drivers={"env": env_derived}, out=out, err=err)
            self.assertEqual(code, 0, err.getvalue())
            payload = json.loads(out.getvalue())
            self.assertEqual(Path(payload["key_path"]).resolve(), mg.grant_key_path(derived_root).resolve())
            self.assertFalse(derived_root.exists())

    def test_dl146_missing_or_failed_proof_signs_no_receipt(self):
        install_grant_key(self.authority)
        signed = []

        def signer(seed, message):
            signed.append(message)
            return ed25519.sign(seed, message)

        fence = self.authority / mg.STORAGE_FENCE_VERIFIED_NAME
        document = json.loads(fence.read_text(encoding="utf-8"))
        document["frozen_sources"]["pg_controldata"] = {}
        fence.write_text(json.dumps(document), encoding="utf-8")
        os.chmod(fence, 0o600)
        with self.assertRaises(mg.MigrateError) as failed:
            self.authorize(sign_fn=signer)
        self.assertEqual(failed.exception.code, "GRANT_PRECONDITION_FAILED")
        write_cold_proof(self.authority)
        source = frozen_mount(self.authority)

        def unreadable():
            raise mg.MigrateError("DARWIN_LSOF_UNPROVEN", "lsof did not finish cleanly")

        def smaps(flags, path):
            return "7f0000000000-7f0000001000 r--p 00000000 00:00 0 %s\nVmFlags: %s\n" % (path, flags)

        control = "p42\nftxt\na \ntREG\nn/usr/lib/dyld\n"
        for label, capture, code in (
            ("source ftxt", {"lsof": control + "p43\nftxt\na \ntREG\nn%s/base/1\n" % source}, "DARWIN_LSOF_FTXT_PRESENT"),
            ("blank access", {"lsof": control + "p43\nf7\na \ntREG\nn%s/base/1\n" % source}, "DARWIN_LSOF_FTXT_PRESENT"),
            ("empty lsof", {"lsof": ""}, "DARWIN_LSOF_UNPROVEN"),
            ("warning only", {"lsof": "lsof: WARNING: can't stat() apfs file system\n"}, "DARWIN_LSOF_UNPROVEN"),
            ("warning tail", {"lsof": control + "      Output information may be incomplete.\n"}, "DARWIN_LSOF_UNPROVEN"),
            ("no mapping seen", {"lsof": "p42\nfcwd\na \ntDIR\nn/\n"}, "DARWIN_LSOF_UNPROVEN"),
            ("empty smaps", {"smaps": ""}, "SOURCE_SMAPS_UNPROVEN"),
            ("garbage smaps", {"smaps": "Permission denied\n"}, "SOURCE_SMAPS_UNPROVEN"),
            ("anonymous smaps", {"smaps": "7f00-7f01 rw-p 00000000 00:00 0\nVmFlags: rd wr mw\n"}, "SOURCE_SMAPS_UNPROVEN"),
            ("writable source", {"smaps": smaps("rd mr mw me", "%s/PG_VERSION" % source)}, "SOURCE_WRITABLE_MAPPING"),
            ("no evidence", {}, "GRANT_PRECONDITION_MISSING"),
            ("failed capture", unreadable, "DARWIN_LSOF_UNPROVEN"),
        ):
            with self.assertRaises(mg.MigrateError) as caught:
                self.authorize(sign_fn=signer, mapping_capture=capture if callable(capture) else lambda: capture)
            self.assertEqual(caught.exception.code, code, label)
        # An old capture left on disk is not evidence: only the live one counts.
        (self.authority / "darwin-lsof-ftxt.txt").write_text(control, encoding="utf-8")
        with mock.patch.object(mg, "capture_source_mappings", unreadable), self.assertRaises(mg.MigrateError) as stale:
            self.authorize(sign_fn=signer, mapping_capture=None)
        self.assertEqual(stale.exception.code, "DARWIN_LSOF_UNPROVEN")
        self.assertEqual(signed, [])
        self.assertEqual(mf.load_manifest(self.manifest)["challenge_state"], "cutover-frozen")
        self.assertFalse(mg.grant_receipt_path(self.authority).exists())

    def test_dl146_source_smaps_vmflags_mw_is_refused(self):
        install_grant_key(self.authority)
        writable = (
            "7f0000000000-7f0000001000 rw-p 00000000 00:00 0 %s/PG_VERSION\n"
            "VmFlags: rd wr mr mw me\n"
        ) % frozen_mount(self.authority)
        with self.assertRaises(mg.MigrateError) as caught:
            self.authorize(mapping_capture=lambda: {"smaps": writable})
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
        self.assertEqual(proved, {"checked": 1, "mapped": 1, "captured": 2, "writable": 0})
        self.assertFalse(mg.grant_receipt_path(self.authority).exists())
        self.assertEqual(mf.load_manifest(self.manifest)["challenge_state"], "cutover-frozen")

    def test_dl146_darwin_lsof_ftxt_mapping_must_be_captured(self):
        install_grant_key(self.authority)
        foreign = "p1\nftxt\nn/usr/lib/dyld\nf5\nn/srv/mega2/PG_VERSION\n"
        self.assertEqual(mg.assert_darwin_lsof_ftxt(foreign, "/srv/mega2"), {
            "captured": 1, "under_source": 0, "path": "/srv/mega2"})
        split = "p1\nftxt\nn/bin/x\np2\nf3\nn/srv/mega2/PG_VERSION\n"
        self.assertEqual(mg.assert_darwin_lsof_ftxt(split, "/srv/mega2")["captured"], 1)
        with self.assertRaises(mg.MigrateError) as caught:
            mg.assert_darwin_lsof_ftxt("p1\nftxt\nn/srv/mega2/base/1\n", "/srv/mega2")
        self.assertEqual(caught.exception.code, "DARWIN_LSOF_FTXT_PRESENT")
        with self.assertRaises(mg.MigrateError) as empty_access:
            mg.assert_darwin_lsof_ftxt("p1\nftxt\na \ntREG\nn/srv/mega2/base/1\n", "/srv/mega2")
        self.assertEqual(empty_access.exception.code, "DARWIN_LSOF_FTXT_PRESENT")
        # A shell whose working directory is the source holds a directory, not a mapping.
        inside = "p1\nftxt\nn/bin/zsh\np2\nfcwd\na \ntDIR\nn/srv/mega2\n"
        self.assertEqual(mg.assert_darwin_lsof_ftxt(inside, "/srv/mega2")["under_source"], 0)
        result = self.authorize(mapping_capture=lambda: {"lsof": foreign})
        self.assertTrue(result["ok"])

    def test_dl146_live_captures_are_complete_or_refused(self):
        proc = self.root / "proc"
        own = proc / str(os.getpid())
        other = proc / "7"
        for path in (own, other):
            path.mkdir(parents=True)
        (proc / "8").mkdir()  # exited between the listing and the read
        (own / "smaps").write_text(
            "7f00-7f01 r-xp 00000000 00:00 0 /usr/bin/python3\nSize: 4 kB\nVmFlags: rd ex mr me\n", encoding="utf-8")
        (other / "smaps").write_text(
            "7f02-7f03 rw-s 00000000 00:00 0 /srv/mega2/base/1\nRss: 4 kB\nVmFlags: rd wr sh mw\n", encoding="utf-8")
        text = mg.capture_linux_smaps(proc)
        self.assertNotIn("Size:", text)
        self.assertEqual(mg.assert_source_smaps_read_only(text, ["/srv/quiet"])["mapped"], 0)
        with self.assertRaises(mg.MigrateError) as caught:
            mg.assert_source_smaps_read_only(text, ["/srv/mega2"])
        self.assertEqual(caught.exception.code, "SOURCE_WRITABLE_MAPPING")
        os.chmod(other / "smaps", 0)
        with self.assertRaises(mg.MigrateError) as hidden:
            mg.capture_linux_smaps(proc)
        self.assertEqual(hidden.exception.code, "SOURCE_SMAPS_UNPROVEN")
        shutil.rmtree(own)
        with self.assertRaises(mg.MigrateError) as blind:
            mg.capture_linux_smaps(proc)
        self.assertEqual(blind.exception.code, "SOURCE_SMAPS_UNPROVEN")

        class Lsof:
            def __init__(self, *answer):
                self.answer = answer
                self.calls = []

            def run(self, argv):
                self.calls.append(argv)
                return self.answer

        me = "p%d\nftxt\nn/usr/bin/python3\n" % os.getpid()
        good = Lsof(0, me, "")
        self.assertEqual(mg.capture_darwin_lsof(good, geteuid=lambda: 0), me)
        self.assertEqual(good.calls, [["/usr/sbin/lsof", "-nP", "-F", "pftan"]])
        for host, uid in (
            (good, 501), (Lsof(1, me, ""), 0), (Lsof(0, me, "lsof: WARNING: can't stat()"), 0),
            (Lsof(0, "p1\nftxt\nn/sbin/launchd\n", ""), 0), (Lsof(0, "", ""), 0),
        ):
            with self.assertRaises(mg.MigrateError) as refused:
                mg.capture_darwin_lsof(host, geteuid=lambda: uid)
            self.assertEqual(refused.exception.code, "DARWIN_LSOF_UNPROVEN")
        with self.assertRaises(mg.MigrateError) as unknown:
            mg.capture_source_mappings("Plan9")
        self.assertEqual(unknown.exception.code, "GRANT_PRECONDITION_MISSING")

    def test_dl146_mount_group_paths_come_from_the_recorded_mounts(self):
        state = mg.read_pre_freeze_state(self.authority)
        state["mount_groups"] = {"/srv/mega2": ["data", "rustfs"]}
        mg.write_pre_freeze_state(self.authority, state)
        with self.assertRaises(mg.MigrateError) as caught:
            mg.require_source_mapping_proofs(
                self.authority, capture=lambda: {"lsof": "p1\nftxt\nn/srv/mega2/data/lib.so\n"})
        self.assertEqual(caught.exception.code, "DARWIN_LSOF_FTXT_PRESENT")
        state["mount_groups"] = {}
        mg.write_pre_freeze_state(self.authority, state)
        with self.assertRaises(mg.MigrateError) as caught:
            mg.require_source_mapping_proofs(self.authority, capture=quiet_mappings)
        self.assertEqual(caught.exception.code, "GRANT_PRECONDITION_MISSING")

    def test_dl146_external_fstab_never_overwritten_on_vi_or_eexist(self):
        fstab = self.root / "fstab"
        fstab.write_text("UUID=OLD /data ext4 rw 0 0\n", encoding="utf-8")
        original = fstab.read_bytes()

        def editor(fd):
            replacement = self.root / "fstab.vi"
            replacement.write_text("UUID=OLD /data ext4 rw 0 0\n/dev/vi /added ext4 rw 0 0\n", encoding="utf-8")
            os.replace(replacement, fstab)
            return mg.full_fsync(fd)

        # An existing-fstab commit runs under the held fstab lock.
        held = mg.acquire_darwin_fstab_lock(str(fstab))
        try:
            with self.assertRaises(mg.MigrateError) as caught:
                mg.commit_fstab_once(
                    str(fstab), "UUID=OLD /data ext4 ro 0 0\n",
                    existed_before=True, created_by_mega2=False, fullfsync=editor,
                    lock_handle=held,
                )
        finally:
            mg.release_darwin_fstab_lock(held)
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
        original_rewrite = mg._rewrite_owned_fstab

        def edit_live():
            live.write_text("UUID=OLD /data ext4 rw 0 0\n/dev/vi /added ext4 rw 0 0\n", encoding="utf-8")

        def render_and_edit(entries, existing=(), **kwargs):
            edit_live()
            return original_render(entries, existing, **kwargs)

        def rewrite_and_edit(text, owned_entries):
            # An existing fstab is rewritten in place of a fresh render; the
            # external `vi` edit lands between the read and the commit either way.
            edit_live()
            return original_rewrite(text, owned_entries)

        mg.render_fstab = render_and_edit
        mg._rewrite_owned_fstab = rewrite_and_edit
        try:
            with self.assertRaises(mg.MigrateError) as live_caught:
                mg.stage1_linux_fstab(str(live), owned, host=Host())
            self.assertEqual(live_caught.exception.code, "FSTAB_ENTRY_CONFLICT")
        finally:
            mg.render_fstab = original_render
            mg._rewrite_owned_fstab = original_rewrite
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
        # A quiesced source has no mapping; the capture still has to show it sees mappings.
        self.assertEqual(mg.assert_source_smaps_read_only(good, ["/srv/mega2", "/srv/other"])["mapped"], 1)
        with self.assertRaises(mg.MigrateError) as missing:
            mg.assert_source_smaps_read_only(good.replace("VmFlags: rd mr me\n", ""), ["/srv/other"])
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
            mg.show_grant_pubkey(authority_root=root, env=self.lock_env, open_fn=failing_open)
        self.assertFalse(sentinel.exists())
        install_grant_key(root)
        calls = []
        result = mg.show_grant_pubkey(authority_root=root, env=self.lock_env, fsync_dir=lambda path: calls.append(str(path)))
        self.assertFalse(result["created"])
        self.assertTrue(calls)

    def test_dl146_each_missing_proof_has_a_distinct_refusal(self):
        install_grant_key(self.authority)
        fence = self.authority / mg.STORAGE_FENCE_VERIFIED_NAME

        def moved(sources):
            sources["external_pg"]["t1"]["mega2"]["tup_inserted"] += 1

        def reset(sources):
            sources["external_pg"]["t1"]["mega2"]["stats_reset"] = "2026-12-03 00:00:00"

        def instant(sources):
            sources["external_pg"]["window"]["sampled_at"] = sources["external_pg"]["window"]["started"]

        cases = (
            ("d_unit", lambda doc: doc["groups"][0].update(unit=None)),
            ("d_unit", lambda doc: doc["groups"][0].update(live_options="rw")),
            ("d_unit", lambda doc: doc.update(groups=[])),
            ("external_t0_t1", lambda doc: moved(doc["frozen_sources"])),
            ("external_t0_t1", lambda doc: reset(doc["frozen_sources"])),
            ("external_t0_t1", lambda doc: instant(doc["frozen_sources"])),
            ("external_t0_t1", lambda doc: doc["frozen_sources"].pop("external_pg")),
            ("pg_controldata", lambda doc: doc["frozen_sources"]["pg_controldata"].update(instance=["", "", ""])),
            ("tree_digest", lambda doc: doc["frozen_sources"].update(tree_digest="0" * 64)),
            ("stage3", lambda doc: doc["frozen_sources"]["cross_storage"].pop("redis")),
            ("stage3", lambda doc: doc["frozen_sources"]["cross_storage"]["rustfs"].update(write_refused=False)),
            ("stage3", lambda doc: doc["frozen_sources"]["cross_storage"].pop("st_rdonly")),
            ("stage3,external_t0_t1,pg_controldata,tree_digest",
             lambda doc: doc["frozen_sources"].update(tx_id="another-freeze")),
            ("stage3,external_t0_t1,pg_controldata,tree_digest", lambda doc: doc.pop("frozen_sources")),
        )
        for failed, change in cases:
            document = json.loads(fence.read_text(encoding="utf-8"))
            change(document)
            fence.write_text(json.dumps(document), encoding="utf-8")
            os.chmod(fence, 0o600)
            with self.assertRaises(mg.MigrateError) as caught:
                self.authorize()
            self.assertEqual(caught.exception.code, "GRANT_PRECONDITION_FAILED")
            self.assertTrue(caught.exception.message.endswith("failed: " + failed), caught.exception.message)
            self.assertFalse(mg.grant_receipt_path(self.authority).exists())
            self.assertEqual(mf.load_manifest(self.manifest)["challenge_state"], "cutover-frozen")
            write_cold_proof(self.authority)
        self.assertTrue(self.authorize()["ok"])

    def test_dl66_dl119_stage3_refuses_a_live_source(self):
        fence = self.authority / mg.STORAGE_FENCE_VERIFIED_NAME
        fence.unlink()
        for overrides, code in (
            ({"pg": frozen_pg(deltas={"mega2": (1, 0, 0)})}, "EXTERNAL_PG_FREEZE_ACTIVITY"),
            ({"pg": frozen_pg(prepared_rows=[{"gid": "g", "database": "mega2"}])},
             "EXTERNAL_PG_PREPARED_XACTS_PRESENT"),
            ({"external_pg": None}, "EXTERNAL_PG_REVOKE_CONNECT_NOT_PROVEN"),
            ({"redis": None}, "STORAGE_PROBE_UNSUPPORTED"),
            ({"rustfs": store_tests.FakeObjectStore({mg.STORAGE_SENTINEL_KEY: "W"}, accepts_writes=True)},
             "STORAGE_SILENCE_VIOLATED"),
            ({"open_fn": os.open}, "STORAGE_SILENCE_VIOLATED"),
        ):
            with self.assertRaises(mg.MigrateError) as caught:
                write_cold_proof(self.authority, **overrides)
            self.assertEqual(caught.exception.code, code)
            self.assertFalse(fence.exists())

    def test_dl146_cold_recheck_samples_the_frozen_source_again(self):
        def prove(pg, statvfs=store_tests.st_rdonly_statvfs):
            return mg.recheck_cold_freeze(
                self.authority, mf.load_manifest(self.manifest),
                cold_proof=mg.frozen_layer_proof(self.authority, frozen_pg=pg, statvfs=statvfs),
            )

        self.assertEqual(prove(frozen_pg())["tx_id"], "freeze-tx-1")
        moved = frozen_pg(deltas={"mega2": (1, 0, 0)})
        moved.sample_calls = 1
        restarted = frozen_pg(identity=dict(pg_tests.IDENTITY, started_at="2027-01-01 00:00:00"))
        for pg, statvfs, code in (
            (moved, store_tests.st_rdonly_statvfs, "EXTERNAL_PG_FREEZE_ACTIVITY"),
            (restarted, store_tests.st_rdonly_statvfs, "GRANT_COLD_PROOF_REQUIRED"),
            (None, store_tests.st_rdonly_statvfs, "GRANT_COLD_PROOF_REQUIRED"),
            (frozen_pg(), store_tests.rw_statvfs, "GRANT_COLD_PROOF_REQUIRED"),
        ):
            with self.assertRaises(mg.MigrateError) as caught:
                prove(pg, statvfs)
            self.assertEqual(caught.exception.code, code)

    def grant_request(self, **overrides):
        sealed = mg.seal_bundle(
            plaintext=overrides.pop("plaintext", b"payload"), passphrase=b"pw", master_salt=b"m" * 16,
            enc_salt=b"e" * 8, header_fields=dict({
                "bundle_kind": overrides.pop("bundle_kind", "cutover"), "project": "mega2",
                "source_deployment_id": "dep-0001", "source_generation": 4, "freeze_seq": 2,
                **{key: value for key, value in mg.grant_public_view(self.authority).items() if key != "key_path"},
            }, **overrides.pop("sealed_header", {})),
        )
        if overrides.pop("exported", True):
            state = mg.read_pre_freeze_state(self.authority)
            state["exported_bundle"] = {"final_snapshot_sha256": sealed["final_snapshot_sha256"]}
            mg.write_pre_freeze_state(self.authority, state)
        bundle = self.root / "cutover.bundle"
        bundle.write_text(json.dumps({
            "header": dict(sealed["header"], **overrides.pop("header", {})),
            "raw_ciphertext": sealed["raw_ciphertext"].hex(),
        }), encoding="utf-8")
        request = {
            "schema": mg.GRANT_REQUEST_SCHEMA, "bundle": str(bundle), "target_id": "target-001",
            "target_challenge": "challenge-abc", "revoke_commit": self.fields["revoke_commit"],
        }
        request.update(overrides)
        path = self.root / "request.json"
        path.write_text(json.dumps(request), encoding="utf-8")
        return path, sealed["final_snapshot_sha256"]

    def issue(self, path, **overrides):
        drivers = {
            "manifest_path": str(self.manifest), "authority_root": str(self.authority), "docker": self.docker,
            "lock_env": self.lock_env, "frozen_pg": frozen_pg(), "statvfs": store_tests.st_rdonly_statvfs,
            "mapping_capture": quiet_mappings,
        }
        drivers.update(overrides)
        out, err = io.StringIO(), io.StringIO()
        rc = mg.migrate_cli(["authorize-cutover", "--grant-receipt", str(path)], out=out, err=err, drivers=drivers)
        return rc, json.loads(out.getvalue() or err.getvalue())

    def test_dl36_public_command_issues_and_replays_one_receipt(self):
        install_grant_key(self.authority)
        path, snapshot = self.grant_request()
        rc, first = self.issue(path)
        self.assertEqual(rc, 0, first)
        self.assertEqual((first["challenge_state"], first["idempotent"]), ("migrated-out", False))
        body = mg.grant_receipt_path(self.authority).read_bytes()
        receipt = json.loads(body)
        mg.verify_grant_receipt(receipt, authority_root=self.authority)
        self.assertEqual(receipt["final_snapshot_sha256"], snapshot)
        self.assertEqual((receipt["source_deployment_id"], receipt["source_generation"], receipt["freeze_seq"]),
                         ("dep-0001", 4, 2))
        self.assertEqual(mf.load_manifest(self.manifest)["active_grant"]["grant_tx_id"], first["grant_tx_id"])
        rc, second = self.issue(path)
        self.assertEqual(rc, 0, second)
        self.assertTrue(second["idempotent"])
        self.assertEqual(mg.grant_receipt_path(self.authority).read_bytes(), body)
        rc, conflict = self.issue(self.grant_request(revoke_commit="0" * 64)[0])
        self.assertEqual((rc, conflict["error"]["code"]), (2, "GRANT_CONFLICT"))
        self.assertEqual(mg.grant_receipt_path(self.authority).read_bytes(), body)

    def test_dl36_public_command_refusals_sign_and_commit_nothing(self):
        install_grant_key(self.authority)
        moved = frozen_pg(deltas={"mega2": (0, 1, 0)})
        moved.sample_calls = 1
        for request, drivers, code in (
            ({"bundle_kind": "drill"}, {}, "GRANT_BUNDLE_KIND"),
            ({"header": {"final_snapshot_sha256": "0" * 64}}, {}, "GRANT_SNAPSHOT_MISMATCH"),
            ({"header": {"source_generation": 9}}, {}, "GRANT_SNAPSHOT_MISMATCH"),
            ({"bundle": "/nonexistent"}, {}, "CUTOVER_BUNDLE_REQUIRED"),
            ({"target_id": ""}, {}, "CUTOVER_GRANT_REQUIRED"),
            ({"source_generation": 4}, {}, "CUTOVER_GRANT_REQUIRED"),
            ({}, {"frozen_pg": moved}, "EXTERNAL_PG_FREEZE_ACTIVITY"),
            ({}, {"docker": MissingAnchorDocker()}, None),
        ):
            before = disk_snapshot(self.authority)
            rc, payload = self.issue(self.grant_request(**request)[0], **drivers)
            self.assertEqual(rc, 2, payload)
            if code is not None:
                self.assertEqual(payload["error"]["code"], code)
            self.assertFalse(mg.grant_receipt_path(self.authority).exists())
            self.assertEqual(mf.load_manifest(self.manifest)["challenge_state"], "cutover-frozen")
            if "docker" in drivers:
                # The anchors are checked before the first lock file is created.
                self.assertEqual(disk_snapshot(self.authority), before)

    def test_dl36_an_archive_of_another_source_or_freeze_grants_nothing(self):
        install_grant_key(self.authority)
        foreign = ed25519.public_key_pem(ed25519.public_key(b"f" * 32)) if hasattr(ed25519, "public_key_pem") else "other"
        cases = [({"sealed_header": {field: value}}, field) for field, value in (
            ("project", "acme"), ("source_deployment_id", "dep-0002"), ("source_generation", 3), ("freeze_seq", 1),
            ("source_grant_key_sha256", "0" * 64), ("source_grant_pubkey_pem", foreign),
        )]
        # Same deployment and sequence, but a digest this freeze never exported.
        cases.append(({"plaintext": b"an earlier freeze", "exported": False}, "not the one this freeze exported"))
        self.grant_request()
        for request, needle in cases:
            path = self.grant_request(**request)[0]
            before = disk_snapshot(self.authority)
            rc, payload = self.issue(path)
            self.assertEqual((rc, payload["error"]["code"]), (2, "GRANT_SOURCE_MISMATCH"), request)
            self.assertIn(needle, payload["error"]["message"])
            self.assertFalse(mg.grant_receipt_path(self.authority).exists())
            document = mf.load_manifest(self.manifest)
            self.assertEqual((document["challenge_state"], document.get("active_grant")), ("cutover-frozen", None))
            after = disk_snapshot(self.authority)
            self.assertEqual({name for name in after if after[name] != before.get(name)} - {
                "mega2-lock-mega2.lock", "mega2-auth-mega2.lock"}, set())

    def test_dl146_supplied_receipt_still_needs_the_frozen_source_proofs(self):
        install_grant_key(self.authority)
        issued = self.authorize()["receipt"]
        document = mf.load_manifest(self.manifest)
        document.update(challenge_state="cutover-frozen", active_grant=None)
        mf.sync_manifest_durable(self.manifest, document)
        receipt = self.root / "receipt.json"
        receipt.write_text(json.dumps(issued), encoding="utf-8")
        (self.authority / mg.STORAGE_FENCE_VERIFIED_NAME).unlink()
        rc, payload = self.issue(receipt)
        self.assertEqual((rc, payload["error"]["code"]), (2, "GRANT_COLD_PROOF_REQUIRED"))
        self.assertEqual(mf.load_manifest(self.manifest)["challenge_state"], "cutover-frozen")
        write_cold_proof(self.authority)
        rc, payload = self.issue(receipt)
        self.assertEqual(rc, 0, payload)
        self.assertEqual(mf.load_manifest(self.manifest)["active_grant"]["grant_tx_id"], issued["grant_tx_id"])

    def test_dl146_drill_import_and_revoke_receipt_cli_are_open_post_127(self):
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
            env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL,
        )
        self.assertEqual(drill.returncode, 2, drill.stdout + drill.stderr)
        self.assertIn("DRILL_ARCHIVE_REQUIRED", drill.stdout + drill.stderr)
        self.assertNotIn("MIGRATE_DRILL_NOT_YET_ENABLED", drill.stdout + drill.stderr)
        revoke = subprocess.run(
            [str(SCRIPT), "--non-interactive", "migrate", "unfreeze", "--revoke-receipt", "/nonexistent"],
            env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL,
        )
        self.assertEqual(revoke.returncode, 2, revoke.stdout + revoke.stderr)
        self.assertIn("REVOKE_RECEIPT_REQUIRED", revoke.stdout + revoke.stderr)
        self.assertNotIn("MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED", revoke.stdout + revoke.stderr)
        self.assertEqual(sorted(path.name for path in Path(env["HOME"]).iterdir()), [])
        for argv, flag, closed_code in (
            (["import", "--intent=drill"], "MIGRATE_DRILL_CLI_OPEN", "MIGRATE_DRILL_NOT_YET_ENABLED"),
            (["unfreeze", "--revoke-receipt", "/nonexistent"], "MIGRATE_REVOKE_RECEIPT_CLI_OPEN",
             "MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED"),
        ):
            with mock.patch.object(mg, flag, False):
                out = io.StringIO()
                err = io.StringIO()
                self.assertEqual(mg.migrate_cli(argv, out=out, err=err), 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], closed_code)
            self.assertEqual(out.getvalue(), "")
        public_pubkey = subprocess.run(
            [str(SCRIPT), "--non-interactive", "migrate", "show-grant-pubkey", "--dry-run"],
            env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL,
        )
        self.assertEqual(public_pubkey.returncode, 0, public_pubkey.stdout + public_pubkey.stderr)
        self.assertTrue(json.loads(public_pubkey.stdout)["dry_run"])
        public = subprocess.run(
            [str(SCRIPT), "--non-interactive", "migrate", "unknown-subcommand"],
            env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL,
        )
        self.assertNotEqual(public.returncode, 0)
        self.assertIn("UNKNOWN_SUBCOMMAND", public.stdout + public.stderr)


class OneEngine:
    """One daemon: the freeze's containers, plus the isolated `pg_dump` runs of the same host."""

    def __init__(self, inner):
        self.inner = inner
        self.dumper = drain_tests.FakeDocker()

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def run(self, *args):
        argv = [str(part) for part in (args[0] if len(args) == 1 and isinstance(args[0], (list, tuple)) else args)]
        if argv[0] == "run" and "pg_dump" in argv:
            return self.dumper.run(argv)
        return self.inner.run(*argv)


class SourceCutoverExportTests(unittest.TestCase):
    """DL-68: `export --intent=cutover` runs one source freeze and seals its bundle."""

    PASSPHRASE = b"cutover-passphrase"

    def setUp(self):
        self.freeze = freeze_tests.Phase1FreezeTests()
        self.drain = drain_tests.Phase1PgDrainAndDumpTests()
        self.addCleanup(self.drain.doCleanups)
        self.addCleanup(self.freeze.doCleanups)
        self.site = self.freeze.make_workspace()
        self.root = self.site["authority"]
        self.docker = self.freeze.docker(self.site)
        install_grant_key(self.root)
        self.out = self.site["root"] / "out"
        self.out.mkdir()
        (self.site["mount"] / "data" / ".mega2-frozen-sentinel").write_text("W", encoding="utf-8")

    def plan(self, **overrides):
        site, preflight = self.site, mock.Mock(return_value={"freeze_manifest": self.site["freeze_manifest"]})
        patcher = mock.patch.object(mg, "migrate_export_preflight", preflight)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.preflight = preflight
        drained = self.pg = self.drain.pg()
        engine = self.engine = OneEngine(self.docker)
        freeze = self.freeze.freeze_kwargs(site, engine, drained)
        freeze.pop("freeze_manifest")
        # One server: the managed roles stay locked out, the control roles keep CONNECT.
        drained.answers.insert(
            0, ("has_database_privilege(r.rolname, %s, 'CONNECT') AS ok", freeze_tests.connect_rows))
        dump = self.drain.dump_kwargs(drained)
        for name in ("lock_state", "out_dir"):
            dump.pop(name)
        dump["control_roles"] = freeze["control_roles"]
        dump["docker"] = engine
        dump.pop("services")
        fstab = site["root"] / "ro-fstab"
        fstab.write_text("UUID=A %s ext4 ro 0 2\n" % site["mount"], encoding="utf-8")
        plan = {
            "preflight": {"manifest_path": freeze["manifest_path"]}, "freeze": freeze, "dump": dump,
            "identity_pg": drain_tests.Mst2IdentityPg(), "out_dir": self.out,
            "payload": lambda document: [
                ("payload/owner", Path(document["renamed"][0]["frozen"]) / ".mega2-owner-mega2")],
            "stage1": lambda document: {"ok": True},
            "stage2": lambda document: {"ok": True, "redis": True, "rustfs": True, "groups": [
                {"mount_point": mount, "st_rdonly": True} for mount in document["mount_groups"]]},
            "stage3": lambda document: {
                "systemd": False, "fstab_path": str(fstab), "statvfs": store_tests.st_rdonly_statvfs,
            },
        }
        plan.update(overrides)
        return plan

    def run_cli(self, plan):
        out, err = io.StringIO(), io.StringIO()
        code = mg.migrate_cli(["export", "--intent=cutover"], out=out, err=err,
                              drivers={"source_freeze": plan, "passphrase": self.PASSPHRASE})
        return code, json.loads(out.getvalue() or err.getvalue())

    def test_dl68_cutover_export_freezes_the_source_and_seals_an_importable_bundle(self):
        code, result = self.run_cli(self.plan())
        self.assertEqual(code, 0, result)
        self.preflight.assert_called_once()
        self.assertEqual(mf.load_manifest(self.site["manifest"])["challenge_state"], "cutover-frozen")
        self.assertFalse((self.site["mount"] / "data").exists())
        state = mg.read_pre_freeze_state(self.root)
        self.assertTrue(state["stage2"]["complete"])
        self.assertTrue(state["sealed_modes"])
        self.assertTrue((self.root / mg.STORAGE_FENCE_VERIFIED_NAME).is_file())
        bundle = Path(result["bundle"])
        self.assertEqual(os.stat(bundle).st_mode & 0o777, 0o600)
        self.assertEqual(sorted(self.out.iterdir()), [bundle])
        # Phase 1 revoked CONNECT; the dump step read that back instead of repeating it.
        self.assertEqual(self.pg.executed, [
            "REVOKE CONNECT ON DATABASE mega2 FROM PUBLIC, mega2_app, views_app",
            "REVOKE CONNECT ON DATABASE views FROM PUBLIC, mega2_app, views_app",
        ])
        # The running authority anchor on the same daemon is not an open barrier.
        self.assertTrue(self.docker.containers["mega2-auth-mega2"]["State"]["Running"])
        header, plaintext = mg.stream_decrypt_with_payload_mac(
            mg.read_cutover_archive(bundle), passphrase=self.PASSPHRASE)
        self.assertEqual(mg.archive_grant_anchor(header), mg.grant_public_view(self.root)["source_grant_key_sha256"])
        self.assertEqual((header["source_deployment_id"], header["source_generation"]), (
            "dep-0001", mf.current_generation(mf.load_manifest(self.site["manifest"]))))
        self.assertEqual(sorted(mg.tar_member_names(plaintext)), [
            "db/mega2.dump", "db/views.dump", "payload/owner", "pg-physical-identity.json"])
        # The grant request of the next step accepts this very bundle.
        fields, _identity = mg.grant_request_inputs({
            "target_id": "t", "target_challenge": "c", "revoke_commit": "r", "bundle": str(bundle),
        }, self.site["manifest"], self.root)
        self.assertEqual(fields["final_snapshot_sha256"], result["final_snapshot_sha256"])
        self.assertEqual(fields["freeze_seq"], 7)
        self.assertTrue(mg.assert_bundle_from_this_freeze(self.root, mf.load_manifest(self.site["manifest"]), _identity))

    def test_dl68_cutover_export_refuses_before_the_first_write(self):
        (self.out / "cutover-tx-1.json").write_text("old", encoding="utf-8")
        before = disk_snapshot(self.site["root"])
        code, result = self.run_cli(self.plan(stage3=None))
        self.assertEqual((code, result["error"]["code"]), (2, "CUTOVER_EXPORT_DRIVERS_REQUIRED"))
        code, result = self.run_cli(self.plan())
        self.assertEqual((code, result["error"]["code"]), (2, "CUTOVER_EXPORT_DESTINATION"))
        plan = self.plan(out_dir=self.site["root"])
        self.preflight.side_effect = mg.MigrateError("PREFLIGHT", "refused")
        code, result = self.run_cli(plan)
        self.assertEqual((code, result["error"]["code"]), (2, "PREFLIGHT"))
        self.preflight.side_effect = None
        divergent = copy.deepcopy(self.site["freeze_manifest"])
        divergent["ports"] = {"mega2": 9100}
        for part, change, code in (
            ("freeze", {"freeze_manifest": divergent}, "PREIMAGE_DRIFT"),
            ("dump", {"databases": ["mega2"]}, "PG_EXPORT_FAILED"),
            ("dump", {"pg_socket_dir": "db.example.internal"}, "PG_EXPORT_ENDPOINT_UNSUPPORTED"),
            ("dump", {"unrelated_pg": None}, "EXTERNAL_PG_UNRELATED_DB_MISSING"),
        ):
            plan = self.plan(out_dir=self.site["root"])
            plan[part].update(change)
            code_seen, result = self.run_cli(plan)
            self.assertEqual((code_seen, result["error"]["code"]), (2, code))
            self.assertEqual(self.pg.executed, [])
            self.assertTrue(self.docker.containers["mega2"]["State"]["Running"])
        after = disk_snapshot(self.site["root"])
        after.pop("ro-fstab")
        self.assertEqual(after, before)

    def test_dl22_the_measured_manifest_is_frozen_even_when_an_equal_one_is_supplied(self):
        plan = self.plan()
        plan["freeze"]["freeze_manifest"] = copy.deepcopy(self.site["freeze_manifest"])
        code, result = self.run_cli(plan)
        self.assertEqual(code, 0, result)

    def test_dl68_the_project_stays_locked_until_the_bundle_is_published(self):
        seen = []

        def contend(step):
            for project_root in (self.root,):
                with self.assertRaises(upd.LockError) as ctx:
                    upd.release_dual_lock(upd.acquire_dual_lock("mega2", authority_root=project_root))
                seen.append((step, ctx.exception.code))

        plan = self.plan()
        for step in ("stage1", "stage2", "stage3", "payload"):
            inner = plan[step]
            plan[step] = lambda document, step=step, inner=inner: (contend(step), inner(document))[1]
        code, result = self.run_cli(plan)
        self.assertEqual(code, 0, result)
        self.assertEqual(seen, [(step, "AUTHORITY_LOCK_BUSY") for step in ("stage1", "stage2", "stage3", "payload")])
        upd.release_dual_lock(upd.acquire_dual_lock("mega2", authority_root=self.root))
        self.assertFalse([name for name in self.docker.containers if name.startswith("mega2-lock-")])

    def held_fstab(self, prepare):
        """Run the export with the real Class A lock of a preflight; return the refusal code."""
        fstab = self.site["root"] / "source-fstab"
        fstab.write_text("# host table\n", encoding="utf-8")

        def free():
            fd = os.open(str(fstab), os.O_RDONLY)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except OSError:
                return False
            finally:
                os.close(fd)

        plan = self.plan()
        plan["freeze"]["fstab_path"] = str(fstab)
        class_a = mg.class_a_precheck(
            self.site["freeze_manifest"], system="Darwin", host=plan["freeze"]["host"], fstab_path=str(fstab),
        )
        self.preflight.return_value["class_a"] = class_a
        self.assertFalse(free())
        prepare(plan, fstab)
        code, result = self.run_cli(plan)
        self.assertIsNone(class_a["platform"]["lock"]["fd"])
        self.assertTrue(free())
        self.assertEqual(code, 0 if "error" not in result else 2)
        return (result.get("error") or {}).get("code")

    def test_dl109_phase1_takes_over_the_preflight_fstab_lock(self):
        self.assertIsNone(self.held_fstab(lambda plan, fstab: None))

    def test_dl109_a_refused_dump_plan_releases_the_fstab_lock(self):
        self.assertEqual(
            self.held_fstab(lambda plan, fstab: plan["dump"].update(databases=[])), "PG_EXPORT_FAILED")

    def test_dl109_an_fstab_replaced_under_the_held_lock_is_refused(self):
        self.assertEqual(
            self.held_fstab(lambda plan, fstab: os.replace(shutil.copy(fstab, str(fstab) + ".new"), fstab)),
            "STORAGE_FENCE_UNPROVABLE")
        self.assertFalse(mg.freeze_state_path(self.root).exists())

    def test_dl68_failed_stage_writes_no_bundle_and_keeps_the_recorded_freeze(self):
        def broken(_document):
            raise mg.MigrateError("STORAGE_FENCE_UNPROVABLE", "still writable")

        code, result = self.run_cli(self.plan(stage2=broken))
        self.assertEqual((code, result["error"]["code"]), (2, "STORAGE_FENCE_UNPROVABLE"))
        self.assertEqual(list(self.out.iterdir()), [])
        self.assertTrue(mg.read_pre_freeze_state(self.root)["failed_stage"].startswith("stage2"))
        self.assertFalse((self.root / mg.STORAGE_FENCE_VERIFIED_NAME).exists())

if __name__ == "__main__":
    unittest.main()
