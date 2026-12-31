"""DL-112: durable `REVOKED` re-entry, `--reprepare`, and the paired target CLI unlock."""
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import manifest as mf
from deploy_local.py import migrator as mg

FINGERPRINT = "ab" * 32
OTHER_FINGERPRINT = "cd" * 32
TARGET_ID = "target-0001"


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


def target_workspace(testcase, root, **overrides):
    authority = Path(root) / "secrets" / "mega2"
    authority.mkdir(mode=0o700, parents=True, exist_ok=True)
    document = {
        "manifest_version": 1, "project": "mega2", "deployment_id": "dep-tgt",
        "generation": 7, "challenge_state": "clean",
    }
    document.update(overrides)
    path = authority / mf.MANIFEST_NAME
    path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)
    docker = provision_write_authority(testcase, authority, document["deployment_id"])
    return {"manifest_path": str(path), "authority_root": str(authority), "target_id": TARGET_ID,
            "docker": docker}


def schema_workspace(testcase, root, **overrides):
    authority = Path(root) / "secrets" / "mega2"
    authority.mkdir(mode=0o700, parents=True, exist_ok=True)
    document = mf.new_manifest("dep-tgt", "mega2", str(authority), generation=7)
    document.update(overrides)
    path = authority / mf.MANIFEST_NAME
    path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)
    docker = provision_write_authority(testcase, authority, document["deployment_id"])
    return {"manifest_path": str(path), "authority_root": str(authority), "target_id": TARGET_ID,
            "docker": docker}


def fail_manifest_sync(manifest_path):
    """Fail the first parent sync that happens after the manifest has left PENDING."""
    parent = Path(manifest_path).parent
    seen = {"armed": False}

    def sync(directory):
        document = {}
        path = Path(manifest_path)
        if path.is_file():
            document = json.loads(path.read_text(encoding="utf-8"))
        if Path(directory) == parent and str(document.get("challenge_state") or "") == "REVOKED":
            seen["armed"] = True
            raise OSError("simulated parent directory fsync failure")
        mf.fsync_dir(directory)

    return sync, seen


def live_deploy(testcase, root, *, project="mega2", schema=False):
    deploy = Path(root) / "deploy"
    authority = deploy / "secrets" / project
    authority.mkdir(mode=0o700, parents=True, exist_ok=True)
    if schema:
        document = mf.new_manifest("dep-tgt", project, str(authority), generation=7)
    else:
        document = {
            "manifest_version": 1, "project": project, "deployment_id": "dep-tgt",
            "generation": 7, "challenge_state": "clean",
        }
    path = authority / mf.MANIFEST_NAME
    path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)
    docker = provision_write_authority(testcase, authority, document["deployment_id"], project=project)
    # The public CLI resolves its own Docker client; answer it with the anchored evidence.
    testcase.enterContext(mock.patch.object(mf, "DockerClient", return_value=docker))
    return deploy, {"manifest_path": str(path), "authority_root": str(authority), "target_id": TARGET_ID,
                    "docker": docker}


class D112RevokeReissueTests(unittest.TestCase):
    """DL-112: durable `REVOKED`, idempotent receipt reissue, `--reprepare` and the paired unlock."""

    def test_dl112_revoked_reentry_reissues_the_same_receipt_after_a_dir_sync_failure(self):
        for factory in (target_workspace, schema_workspace):
            with tempfile.TemporaryDirectory() as tmp:
                workspace = factory(self, tmp)
                mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=workspace)
                sync, seen = fail_manifest_sync(workspace["manifest_path"])
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.revoke_cutover({}, drivers=dict(workspace, dir_sync=sync))
                self.assertIn(caught.exception.code, ("MANIFEST_SYNC_PENDING", "MANIFEST_DIR_SYNC_PENDING"))
                self.assertTrue(seen["armed"])
                self.assertTrue(mf.pending_sync(Path(workspace["manifest_path"])))
                document = mf.load_manifest(Path(workspace["manifest_path"]))
                self.assertEqual(document["challenge_state"], "REVOKED")
                self.assertEqual(document["generation"], 7)
                receipt = Path(workspace["authority_root"]) / "revoke-receipt.json"
                # REVOKED is not durable yet, so no transferable receipt may exist.
                self.assertFalse(receipt.exists())
                result = mg.revoke_cutover({}, drivers=workspace)
                self.assertTrue(result["reissued"])
                self.assertEqual(result["challenge_state"], "REVOKED")
                self.assertEqual(os.stat(receipt).st_mode & 0o777, 0o600)
                first = json.loads(receipt.read_text(encoding="utf-8"))
                self.assertEqual(mg.revoke_receipt_sha256(first), document["target_revoke"]["receipt_sha256"])
                self.assertEqual(result["revoke_commit"], first["revoke_commit"])
                self.assertFalse(result["bumped"])
                self.assertEqual(result["generation"], 7)
                self.assertFalse(mf.pending_sync(Path(workspace["manifest_path"])))
                recovered = json.loads(receipt.read_text(encoding="utf-8"))
                self.assertEqual(recovered["revoke_commit"], first["revoke_commit"])
                self.assertEqual(mg.revoke_receipt_commit(recovered), first["revoke_commit"])
                self.assertEqual(mg.revoke_receipt_sha256(recovered), result["receipt_sha256"])
                with self.assertRaises(mg.MigrateError) as blocked:
                    mg.revoke_cutover({}, drivers=workspace)
                self.assertEqual(blocked.exception.code, "AUTHORITY_STATE_BLOCKED")
                self.assertEqual(mf.load_manifest(Path(workspace["manifest_path"]))["generation"], 7)

    def test_dl112_second_reissue_failure_still_recovers_the_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = schema_workspace(self, tmp)
            mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=workspace)
            sync, _seen = fail_manifest_sync(workspace["manifest_path"])
            with self.assertRaises(mg.MigrateError):
                mg.revoke_cutover({}, drivers=dict(workspace, dir_sync=sync))
            receipt = Path(workspace["authority_root"]) / "revoke-receipt.json"
            recorded = mf.load_manifest(Path(workspace["manifest_path"]))["target_revoke"]["receipt_sha256"]

            def fail_receipt(directory):
                raise OSError("receipt directory sync failed")

            with self.assertRaises(mg.MigrateError):
                mg.revoke_cutover({}, drivers=dict(workspace, dir_sync=fail_receipt))
            self.assertTrue(mf.pending_sync(Path(workspace["manifest_path"])))
            self.assertFalse(receipt.exists())

            real_write = mg.write_revoke_receipt
            with mock.patch.object(mg, "write_revoke_receipt",
                                   side_effect=lambda root, doc, dir_sync=None: real_write(
                                       root, doc, dir_sync=fail_receipt)):
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.revoke_cutover({}, drivers=workspace)
            self.assertEqual(caught.exception.code, "REVOKE_RECEIPT_WRITE_FAILED")
            self.assertFalse(mf.pending_sync(Path(workspace["manifest_path"])))
            self.assertFalse(receipt.exists())
            result = mg.revoke_cutover({}, drivers=workspace)
            self.assertTrue(result["reissued"])
            self.assertEqual(mg.revoke_receipt_sha256(json.loads(receipt.read_text(encoding="utf-8"))), recorded)

    def test_dl112_reprepare_retry_after_a_failed_receipt_unlink_keeps_the_commitment(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = target_workspace(self, tmp)
            mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=workspace)
            mg.revoke_cutover({}, drivers=workspace)
            root = Path(workspace["authority_root"])
            old_receipt = (root / "revoke-receipt.json").read_bytes()
            with mock.patch.object(mg, "invalidate_old_receipt",
                                   side_effect=mg.MigrateError("REVOKE_RECEIPT_PERMISSION_DENIED", "busy")):
                with self.assertRaises(mg.MigrateError):
                    mg.reprepare_target({}, drivers=workspace)
            staged = json.loads((root / "revoke-secret.next.json").read_text(encoding="utf-8"))
            recovered = mg.reprepare_target({}, drivers=workspace)
            self.assertTrue(recovered["invalidated_receipt"])
            self.assertEqual(recovered["revoke_commit"], mg.revoke_commit_for(
                staged["revoke_secret"], target_id=TARGET_ID, target_challenge=staged["challenge"]))
            # The voided receipt reappearing must not rotate an issued commitment.
            (root / "revoke-receipt.json").write_bytes(old_receipt)
            os.chmod(root / "revoke-receipt.json", 0o600)
            again = mg.reprepare_target({}, drivers=workspace)
            self.assertEqual(again["revoke_commit"], recovered["revoke_commit"])
            self.assertEqual(again["challenge"], recovered["challenge"])
            self.assertFalse((root / "revoke-receipt.json").exists())

    def test_dl112_lost_secret_of_a_committed_challenge_is_never_minted_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = target_workspace(self, tmp)
            mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=workspace)
            mg.revoke_cutover({}, drivers=workspace)
            mg.reprepare_target({}, drivers=workspace)
            secret = Path(workspace["authority_root"]) / "revoke-secret.json"
            secret.unlink()
            with self.assertRaises(mg.MigrateError) as caught:
                mg.reprepare_target({}, drivers=workspace)
            self.assertEqual(caught.exception.code, "REVOKE_SECRET_REQUIRED")
            self.assertFalse(secret.exists())

    def test_dl112_reprepare_issues_a_new_challenge_and_voids_the_old_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = target_workspace(self, tmp)
            prepared = mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=workspace)
            revoked = mg.revoke_cutover({}, drivers=workspace)
            result = mg.reprepare_target({}, drivers=workspace)
            self.assertEqual(result["challenge_state"], "PENDING")
            self.assertNotEqual(result["challenge"], prepared["challenge"])
            self.assertEqual(result["previous_challenge"], prepared["challenge"])
            self.assertEqual(result["old_revoke_commit"], revoked["target_revoke_commit"])
            self.assertTrue(result["invalidated_receipt"])
            self.assertIn(revoked["target_revoke_commit"], result["invalidated_receipts"])
            self.assertFalse((Path(workspace["authority_root"]) / "revoke-receipt.json").exists())
            document = mf.load_manifest(Path(workspace["manifest_path"]))
            self.assertEqual(document["challenge_state"], "PENDING")
            self.assertEqual(document["target_prepare"]["challenge"], result["challenge"])
            self.assertIsNone(document.get("target_revoke"))
            self.assertTrue(mf.receipt_is_invalidated(document, revoked["target_revoke_commit"]))
            self.assertEqual(document["generation"], 7)
            secret_path = Path(workspace["authority_root"]) / "revoke-secret.json"
            self.assertEqual(os.stat(secret_path).st_mode & 0o777, 0o600)
            secret = json.loads(secret_path.read_text(encoding="utf-8"))
            self.assertEqual(secret["challenge"], result["challenge"])
            second = mg.revoke_cutover({}, drivers=workspace)
            self.assertNotEqual(second["revoke_commit"], revoked["revoke_commit"])
            self.assertTrue(second["ok"])
            self.assertEqual(second["challenge_state"], "REVOKED")

    def test_dl112_reprepare_recovers_after_a_dir_sync_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = schema_workspace(self, tmp)
            prepared = mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=workspace)
            mg.revoke_cutover({}, drivers=workspace)
            receipt = Path(workspace["authority_root"]) / "revoke-receipt.json"
            old_receipt = receipt.read_bytes()

            def fail_once(directory):
                document = mf.load_manifest(Path(workspace["manifest_path"])) or {}
                if str(document.get("challenge_state") or "") == "PENDING" and (
                    document.get("target_prepare") or {}
                ).get("challenge") != prepared["challenge"]:
                    raise OSError("reprepare directory sync failed")
                mf.fsync_dir(directory)

            with self.assertRaises(mg.MigrateError):
                mg.reprepare_target({}, drivers=dict(workspace, dir_sync=fail_once))
            document = mf.load_manifest(Path(workspace["manifest_path"]))
            self.assertEqual(document["challenge_state"], "PENDING")
            self.assertNotEqual(document["target_prepare"]["challenge"], prepared["challenge"])
            recovered = mg.reprepare_target({}, drivers=workspace)
            self.assertEqual(recovered["challenge"], document["target_prepare"]["challenge"])
            self.assertEqual(recovered["challenge_state"], "PENDING")
            self.assertFalse(receipt.exists())
            secret = json.loads((Path(workspace["authority_root"]) / "revoke-secret.json").read_text(encoding="utf-8"))
            self.assertEqual(secret["challenge"], recovered["challenge"])
            self.assertNotEqual(receipt.read_bytes() if receipt.exists() else b"", old_receipt)
            second = mg.revoke_cutover({}, drivers=workspace)
            self.assertEqual(second["challenge_state"], "REVOKED")

    def test_dl112_committed_target_permanently_refuses_revoke_cutover_and_reprepare(self):
        for state in ("committing", "COMMITTED"):
            with tempfile.TemporaryDirectory() as tmp:
                workspace = target_workspace(self, tmp, challenge_state=state)
                before = Path(workspace["manifest_path"]).read_bytes()
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.revoke_cutover({}, drivers=workspace)
                self.assertEqual(caught.exception.code, "CUTOVER_COMMITTED", state)
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.reprepare_target({}, drivers=workspace)
                self.assertEqual(caught.exception.code, "WRITE_AUTHORITY_FENCED", state)
                self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), before)
                self.assertEqual(mf.load_manifest(Path(workspace["manifest_path"]))["challenge_state"], state)

    def test_dl112_prepare_target_and_revoke_cutover_clis_open_paired(self):
        private = Path(self.enter_private_env())
        gates = mg.migrate_gate_state()
        self.assertTrue(gates["migrate prepare-target"])
        self.assertTrue(gates["migrate revoke-cutover"])
        self.assertTrue(mg.MIGRATE_TARGET_CLI_OPEN)
        self.assertTrue(mg.MIGRATE_REVOKE_CUTOVER_CLI_OPEN)
        # Post-127 the authorize/import cutover entries are open too; only standalone
        # `migrate cutover` stays unwired.
        self.assertTrue(mg.MIGRATE_AUTHORIZE_CUTOVER_CLI_OPEN)
        self.assertTrue(mg.MIGRATE_CUTOVER_CLI_OPEN)
        self.assertTrue(gates["migrate authorize-cutover"])
        self.assertFalse(gates["migrate cutover"])
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(mg.migrate_cli(["authorize-cutover"], out=out, err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "CUTOVER_GRANT_REQUIRED")
        self.assertNotIn("MIGRATE_CUTOVER_NOT_YET_ENABLED", err.getvalue())
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(mg.migrate_cli(["cutover"], out=out, err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_ENTRY_UNWIRED")
        with mock.patch.object(mg, "MIGRATE_AUTHORIZE_CUTOVER_CLI_OPEN", False):
            out, err = io.StringIO(), io.StringIO()
            self.assertEqual(mg.migrate_cli(["authorize-cutover"], out=out, err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_CUTOVER_NOT_YET_ENABLED")
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(mg.migrate_cli(["prepare-target", "--source-grant-key-sha256", FINGERPRINT],
                                        out=out, err=err), 0)
        preflight = json.loads(out.getvalue())
        self.assertEqual(preflight["preflight"], "PREPARE_TARGET_PREFLIGHT")
        self.assertFalse(preflight["wrote"])
        self.assertNotIn("MIGRATE_TARGET_NOT_YET_ENABLED", out.getvalue() + err.getvalue())
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(mg.migrate_cli(["prepare-target"], out=out, err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "SOURCE_GRANT_KEY_REQUIRED")
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(mg.migrate_cli(["prepare-target", "--source-grant-key-sha256", "ABC"],
                                        out=out, err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "SOURCE_GRANT_KEY_INVALID")
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(mg.migrate_cli(["revoke-cutover"], out=out, err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "REVOKE_TARGET_REQUIRED")
        self.assertNotIn("MIGRATE_REVOKE_CUTOVER_NOT_YET_ENABLED", err.getvalue())
        self.assertEqual(sorted(path.name for path in private.iterdir()), [])

    def enter_private_env(self):
        """Run in-process CLI calls against a private HOME / deploy root, never the real one."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = mock.patch.dict(os.environ, {
            "HOME": str(Path(tmp.name) / "home"),
            "MEGA2_DEPLOY_DIR": str(Path(tmp.name) / "deploy"),
            "XDG_CONFIG_HOME": str(Path(tmp.name) / "xdg"),
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("MEGA2_PROJECT", None)
        return tmp.name

    def test_dl112_public_cli_resolves_the_live_target_without_injected_drivers(self):
        with tempfile.TemporaryDirectory() as tmp:
            deploy, workspace = live_deploy(self, tmp, schema=True)
            previous = {key: os.environ.get(key) for key in ("MEGA2_DEPLOY_DIR", "MEGA2_PROJECT")}
            os.environ["MEGA2_DEPLOY_DIR"] = str(deploy)
            os.environ.pop("MEGA2_PROJECT", None)
            try:
                out, err = io.StringIO(), io.StringIO()
                self.assertEqual(mg.migrate_cli(
                    ["prepare-target", "--source-grant-key-sha256", FINGERPRINT], out=out, err=err,
                ), 0)
                self.assertIn("PREPARE_TARGET_PREFLIGHT", out.getvalue())
                self.assertEqual(mf.load_manifest(Path(workspace["manifest_path"]))["challenge_state"], "PENDING")
                out, err = io.StringIO(), io.StringIO()
                self.assertEqual(mg.migrate_cli(["revoke-cutover"], out=out, err=err), 0)
                self.assertEqual(json.loads(out.getvalue())["challenge_state"], "REVOKED")
                out, err = io.StringIO(), io.StringIO()
                self.assertEqual(mg.migrate_cli(["prepare-target", "--reprepare"], out=out, err=err), 0)
                self.assertEqual(json.loads(out.getvalue())["challenge_state"], "PENDING")
                out, err = io.StringIO(), io.StringIO()
                self.assertEqual(mg.migrate_cli(["revoke-cutover"], out=out, err=err), 0)
                out, err = io.StringIO(), io.StringIO()
                self.assertEqual(mg.migrate_cli(["prepare-target", "--abandon"], out=out, err=err), 0)
                self.assertEqual(mf.load_manifest(Path(workspace["manifest_path"]))["challenge_state"], "clean")
            finally:
                for key, value in previous.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value

    def test_dl112_public_committed_revoke_reads_the_live_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            deploy, workspace = live_deploy(self, tmp)
            path = Path(workspace["manifest_path"])
            document = json.loads(path.read_text(encoding="utf-8"))
            document["challenge_state"] = "COMMITTED"
            path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            os.chmod(path, 0o600)
            previous = os.environ.get("MEGA2_DEPLOY_DIR")
            os.environ["MEGA2_DEPLOY_DIR"] = str(deploy)
            os.environ["MEGA2_PROJECT"] = "mega2"
            try:
                out, err = io.StringIO(), io.StringIO()
                self.assertEqual(mg.migrate_cli(["revoke-cutover"], out=out, err=err), 2)
                self.assertEqual(json.loads(err.getvalue())["error"]["code"], "CUTOVER_COMMITTED")
            finally:
                if previous is None:
                    os.environ.pop("MEGA2_DEPLOY_DIR", None)
                else:
                    os.environ["MEGA2_DEPLOY_DIR"] = previous

    def test_dl112_reprepare_refuses_pending_without_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = target_workspace(self, tmp)
            mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=workspace)
            before = Path(workspace["manifest_path"]).read_bytes()
            with self.assertRaises(mg.MigrateError) as caught:
                mg.reprepare_target({}, drivers=workspace)
            self.assertEqual(caught.exception.code, "WRITE_AUTHORITY_FENCED")
            self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), before)
            self.assertTrue((Path(workspace["authority_root"]) / "revoke-secret.json").exists())

    def test_dl112_foreign_receipt_refuses_reissue_and_retry_recovers(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = target_workspace(self, tmp)
            mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=workspace)
            sync, _seen = fail_manifest_sync(workspace["manifest_path"])
            with self.assertRaises(mg.MigrateError):
                mg.revoke_cutover({}, drivers=dict(workspace, dir_sync=sync))
            receipt = Path(workspace["authority_root"]) / "revoke-receipt.json"
            self.assertFalse(receipt.exists())
            recorded = mf.load_manifest(Path(workspace["manifest_path"]))["target_revoke"]
            payload = {"schema": "mega2.revoke-receipt.v1", "revoke_commit": "00" * 32}
            receipt.write_text(json.dumps(payload), encoding="utf-8")
            os.chmod(receipt, 0o600)
            with self.assertRaises(mg.MigrateError) as caught:
                mg.revoke_cutover({}, drivers=workspace)
            self.assertEqual(caught.exception.code, "REVOKE_RECEIPT_MISMATCH")
            self.assertTrue(mf.pending_sync(Path(workspace["manifest_path"])))
            self.assertEqual(mf.load_manifest(Path(workspace["manifest_path"]))["challenge_state"], "REVOKED")
            receipt.unlink()
            result = mg.revoke_cutover({}, drivers=workspace)
            self.assertTrue(result["reissued"])
            self.assertEqual(json.loads(receipt.read_text(encoding="utf-8"))["revoke_commit"], recorded["revoke_commit"])
            self.assertFalse(mf.pending_sync(Path(workspace["manifest_path"])))

    def test_dl112_reissue_refuses_a_tampered_recorded_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = target_workspace(self, tmp)
            mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=workspace)
            sync, _seen = fail_manifest_sync(workspace["manifest_path"])
            with self.assertRaises(mg.MigrateError):
                mg.revoke_cutover({}, drivers=dict(workspace, dir_sync=sync))
            path = Path(workspace["manifest_path"])
            document = json.loads(path.read_text(encoding="utf-8"))
            document["target_revoke"]["receipt_sha256"] = "00" * 32
            path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            os.chmod(path, 0o600)
            before = path.read_bytes()
            with self.assertRaises(mg.MigrateError) as caught:
                mg.revoke_cutover({}, drivers=workspace)
            self.assertEqual(caught.exception.code, "REVOKE_RECEIPT_MISMATCH")
            self.assertEqual(path.read_bytes(), before)
            self.assertTrue(mf.pending_sync(path))

    def test_dl112_plain_prepare_on_revoked_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = target_workspace(self, tmp)
            mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=workspace)
            mg.revoke_cutover({}, drivers=workspace)
            before = Path(workspace["manifest_path"]).read_bytes()
            receipt = Path(workspace["authority_root"]) / "revoke-receipt.json"
            receipt_before = receipt.read_bytes()
            with self.assertRaises(mg.MigrateError) as caught:
                mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=workspace)
            self.assertEqual(caught.exception.code, "TARGET_REPREPARE_REQUIRED")
            self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), before)
            self.assertEqual(receipt.read_bytes(), receipt_before)

    def test_dl112_reprepare_refuses_a_mismatched_fingerprint_and_residual_fence(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = target_workspace(self, tmp)
            mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=workspace)
            mg.revoke_cutover({}, drivers=workspace)
            before = Path(workspace["manifest_path"]).read_bytes()
            with self.assertRaises(mg.MigrateError) as caught:
                mg.reprepare_target({"source_grant_key_sha256": OTHER_FINGERPRINT}, drivers=workspace)
            self.assertEqual(caught.exception.code, "SOURCE_GRANT_KEY_MISMATCH")
            self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), before)
            held = Path(workspace["authority_root"]) / "rollback-compose-held.yml"
            held.write_text("services: {}\n", encoding="utf-8")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.reprepare_target({}, drivers=workspace)
            self.assertEqual(caught.exception.code, "RESIDUAL_FENCE_STATE")
            self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), before)
            self.assertTrue((Path(workspace["authority_root"]) / "revoke-receipt.json").exists())

    def test_dl112_dry_run_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = target_workspace(self, tmp)
            before = Path(workspace["manifest_path"]).read_bytes()
            names = sorted(Path(workspace["authority_root"]).iterdir())
            out, err = io.StringIO(), io.StringIO()
            self.assertEqual(mg.migrate_cli(
                ["prepare-target", "--dry-run", "--source-grant-key-sha256", FINGERPRINT],
                drivers=workspace, out=out, err=err,
            ), 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "DRY_RUN_FORBIDDEN")
            self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), before)
            self.assertEqual(sorted(Path(workspace["authority_root"]).iterdir()), names)
            mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=workspace)
            before = Path(workspace["manifest_path"]).read_bytes()
            out, err = io.StringIO(), io.StringIO()
            self.assertEqual(mg.migrate_cli(["revoke-cutover", "--dry-run"], drivers=workspace, out=out, err=err), 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "DRY_RUN_FORBIDDEN")
            self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), before)
            self.assertEqual(mf.load_manifest(Path(workspace["manifest_path"]))["challenge_state"], "PENDING")

    def test_dl112_preflight_refuses_a_manifest_under_another_project(self):
        with tempfile.TemporaryDirectory() as tmp:
            deploy, _workspace = live_deploy(self, tmp, project="acme")
            previous_deploy = os.environ.get("MEGA2_DEPLOY_DIR")
            previous_project = os.environ.get("MEGA2_PROJECT")
            os.environ["MEGA2_DEPLOY_DIR"] = str(deploy)
            os.environ.pop("MEGA2_PROJECT", None)
            try:
                out, err = io.StringIO(), io.StringIO()
                self.assertEqual(mg.migrate_cli(
                    ["prepare-target", "--source-grant-key-sha256", FINGERPRINT], out=out, err=err,
                ), 0)
                self.assertEqual(json.loads(out.getvalue())["challenge_state"], "PENDING")
                os.environ["MEGA2_PROJECT"] = "mega2"
                out, err = io.StringIO(), io.StringIO()
                self.assertEqual(mg.migrate_cli(
                    ["prepare-target", "--source-grant-key-sha256", FINGERPRINT], out=out, err=err,
                ), 2)
                self.assertEqual(json.loads(err.getvalue())["error"]["code"], "TARGET_PROJECT_MISMATCH")
            finally:
                if previous_deploy is None:
                    os.environ.pop("MEGA2_DEPLOY_DIR", None)
                else:
                    os.environ["MEGA2_DEPLOY_DIR"] = previous_deploy
                if previous_project is None:
                    os.environ.pop("MEGA2_PROJECT", None)
                else:
                    os.environ["MEGA2_PROJECT"] = previous_project


if __name__ == "__main__":
    unittest.main()
