"""DL-96: `revoke-cutover` baseline revoke and the `--abandon` / `wipe --confirm-wipe`
legal exit from `REVOKED`."""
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


def prepared_workspace(testcase, root, *, challenge_state="clean"):
    authority = Path(root) / "secrets" / "mega2"
    authority.mkdir(mode=0o700, parents=True, exist_ok=True)
    document = {
        "manifest_version": 1,
        "project": "mega2",
        "deployment_id": "dep-tgt",
        "generation": 5,
        "challenge_state": challenge_state,
    }
    path = authority / mf.MANIFEST_NAME
    path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)
    docker = provision_write_authority(testcase, authority, document["deployment_id"])
    return {"manifest_path": str(path), "authority_root": str(authority), "target_id": TARGET_ID,
            "docker": docker}


def revoked_workspace(testcase, root, *, assets=None):
    workspace = prepared_workspace(testcase, root)
    drivers = dict(workspace)
    if assets is not None:
        drivers["assets"] = list(assets)
    mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=drivers)
    mg.revoke_cutover({}, drivers=workspace)
    return workspace


def isolate_cli_env(testcase):
    """Point HOME / MEGA2_DEPLOY_DIR / XDG_CONFIG_HOME at a private tree for in-process CLI calls."""
    tmp = tempfile.TemporaryDirectory()
    testcase.addCleanup(tmp.cleanup)
    root = Path(tmp.name)
    patcher = mock.patch.dict(os.environ, {
        "HOME": str(root / "home"),
        "MEGA2_DEPLOY_DIR": str(root / "deploy"),
        "XDG_CONFIG_HOME": str(root / "xdg"),
    })
    patcher.start()
    testcase.addCleanup(patcher.stop)
    return root


class D96RevokeAndExitTests(unittest.TestCase):
    """DL-96: the `PENDING -> REVOKED` commit, the receipt and the two legal exits."""

    def test_dl96_revoke_cutover_accepts_only_pending_and_commits_revoked_without_a_bump(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = prepared_workspace(self, tmp)
            before = Path(workspace["manifest_path"]).read_bytes()
            info = mf.inspect_local_write_authority(
                workspace["manifest_path"], "migrate_revoke_cutover",
                read_only=True, authority_root=workspace["authority_root"], docker=workspace["docker"],
            )
            self.assertFalse(info["allowed"])
            self.assertEqual(info["error"]["code"], "AUTHORITY_STATE_BLOCKED")
            seen = []
            original = mf.inspect_local_write_authority

            def wrapped(manifest, op, read_only=True, **kwargs):
                seen.append((op, read_only))
                return original(manifest, op, read_only=read_only, **kwargs)

            with mock.patch.object(mf, "inspect_local_write_authority", side_effect=wrapped):
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.revoke_cutover({}, drivers=workspace)
            self.assertEqual(caught.exception.code, "AUTHORITY_STATE_BLOCKED")
            self.assertIn(("migrate_revoke_cutover", True), seen)
            self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), before)

            mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=workspace)
            info = mf.inspect_local_write_authority(
                workspace["manifest_path"], "migrate_revoke_cutover",
                read_only=True, authority_root=workspace["authority_root"], docker=workspace["docker"],
            )
            self.assertTrue(info["allowed"])
            synced = []
            original_sync = mf.sync_manifest_durable

            def sync_wrapped(path, document=None, **kwargs):
                synced.append(str(path))
                return original_sync(path, document, **kwargs)

            with mock.patch.object(mf, "sync_manifest_durable", side_effect=sync_wrapped):
                result = mg.revoke_cutover({}, drivers=workspace)
            self.assertTrue(synced)
            self.assertEqual(result["challenge_state"], "REVOKED")
            self.assertEqual(result["generation"], 5)
            self.assertFalse(result["bumped"])
            self.assertNotIn("revoke_secret", result)
            document = mf.load_manifest(Path(workspace["manifest_path"]))
            self.assertEqual(document["challenge_state"], "REVOKED")
            self.assertEqual(document["generation"], 5)
            receipt_path = Path(result["receipt_path"])
            self.assertEqual(receipt_path.name, "revoke-receipt.json")
            self.assertEqual(os.stat(receipt_path).st_mode & 0o777, 0o600)
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            self.assertEqual(receipt["schema"], "mega2.revoke-receipt.v1")
            self.assertEqual(receipt["target_id"], TARGET_ID)
            self.assertEqual(receipt["target_challenge"], document["target_prepare"]["challenge"])
            self.assertEqual(receipt["revoke_commit"], result["revoke_commit"])
            self.assertEqual(document["target_revoke"]["revoke_commit"], result["target_revoke_commit"])
            self.assertEqual(mg.revoke_receipt_sha256(receipt), result["receipt_sha256"])
            revoked_bytes = Path(workspace["manifest_path"]).read_bytes()
            with self.assertRaises(mg.MigrateError) as caught:
                mg.revoke_cutover({}, drivers=workspace)
            self.assertEqual(caught.exception.code, "AUTHORITY_STATE_BLOCKED")
            self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), revoked_bytes)
            info = mf.inspect_local_write_authority(
                workspace["manifest_path"], "migrate_revoke_cutover",
                read_only=True, authority_root=workspace["authority_root"], docker=workspace["docker"],
            )
            self.assertFalse(info["allowed"])
            self.assertEqual(info["error"]["code"], "AUTHORITY_STATE_BLOCKED")

    def test_dl96_source_reader_consumes_the_target_receipt_against_the_grant(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = prepared_workspace(self, tmp)
            prepared = mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=workspace)
            secret = mg.read_revoke_secret(workspace["authority_root"])
            result = mg.revoke_cutover({}, drivers=workspace)
            receipt = mg.load_revoke_receipt(result["receipt_path"])
            derived = mg.revoke_receipt_commit(receipt)
            self.assertEqual(derived, mg.derive_revoke_commit(
                TARGET_ID, prepared["challenge"], secret["revoke_secret"],
            ))
            grant = {
                "active_grant": {
                    "target_id": TARGET_ID,
                    "target_challenge": prepared["challenge"],
                    "revoke_commit": derived,
                }
            }
            verified = mg.verify_revoke_receipt(receipt, grant)
            self.assertEqual(verified["revoke_commit"], derived)
            tampered = dict(receipt)
            tampered["revoke_secret"] = "00" * 32
            with self.assertRaises(mg.MigrateError) as caught:
                mg.revoke_receipt_commit(tampered)
            self.assertEqual(caught.exception.code, "REVOKE_RECEIPT_MISMATCH")
            self.assertNotIn(secret["revoke_secret"], json.dumps(result))

    def test_dl96_revoke_cutover_refuses_a_foreign_revoke_secret(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = prepared_workspace(self, tmp)
            mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=workspace)
            secret_path = Path(workspace["authority_root"]) / "revoke-secret.json"
            payload = json.loads(secret_path.read_text(encoding="utf-8"))
            payload["challenge"] = "0" * 64
            secret_path.write_text(json.dumps(payload), encoding="utf-8")
            os.chmod(secret_path, 0o600)
            before = Path(workspace["manifest_path"]).read_bytes()
            with self.assertRaises(mg.MigrateError) as caught:
                mg.revoke_cutover({}, drivers=workspace)
            self.assertEqual(caught.exception.code, "REVOKE_SECRET_MISMATCH")
            self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), before)
            self.assertEqual(mf.load_manifest(Path(workspace["manifest_path"]))["challenge_state"], "PENDING")
            self.assertFalse((Path(workspace["authority_root"]) / "revoke-receipt.json").exists())

            payload["challenge"] = mf.load_manifest(Path(workspace["manifest_path"]))["target_prepare"]["challenge"]
            payload["target_id"] = "other-target"
            secret_path.write_text(json.dumps(payload), encoding="utf-8")
            os.chmod(secret_path, 0o600)
            with self.assertRaises(mg.MigrateError) as caught:
                mg.revoke_cutover({}, drivers=workspace)
            self.assertEqual(caught.exception.code, "REVOKE_SECRET_MISMATCH")
            self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), before)
            self.assertFalse((Path(workspace["authority_root"]) / "revoke-receipt.json").exists())

    def test_dl96_abandon_exits_revoked_to_a_clean_single_machine(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = revoked_workspace(self, tmp)
            result = mg.prepare_target({"abandon": True}, drivers=workspace)
            self.assertEqual(result["mode"], "abandon")
            self.assertEqual(result["challenge_state"], "clean")
            document = mf.load_manifest(Path(workspace["manifest_path"]))
            self.assertEqual(document["challenge_state"], "clean")
            self.assertIsNone(document["target_prepare"])
            self.assertIsNone(document.get("target_revoke"))
            self.assertIsNone(document.get("source_grant_key_sha256"))
            self.assertEqual(document["generation"], 5)
            self.assertEqual(mf.target_revoke_residue_total(document), 0)
            self.assertFalse((Path(workspace["authority_root"]) / "revoke-receipt.json").exists())
            self.assertFalse((Path(workspace["authority_root"]) / "revoke-secret.json").exists())
            info = mf.inspect_local_write_authority(
                workspace["manifest_path"], "deploy", read_only=True,
                authority_root=workspace["authority_root"], docker=workspace["docker"],
            )
            self.assertTrue(info["allowed"])
            again = mg.prepare_target({"source_grant_key_sha256": OTHER_FINGERPRINT}, drivers=workspace)
            self.assertEqual(again["challenge_state"], "PENDING")
            self.assertEqual(again["source_grant_key_sha256"], OTHER_FINGERPRINT)

    def test_dl96_abandon_and_wipe_are_refused_in_pending_and_committing(self):
        accepted = 0
        for state in ("PENDING", "committing"):
            with tempfile.TemporaryDirectory() as tmp:
                workspace = prepared_workspace(self, tmp, challenge_state=state)
                before = Path(workspace["manifest_path"]).read_bytes()
                try:
                    mg.exit_revoked({"abandon": True}, drivers=workspace)
                    accepted += 1
                except mg.MigrateError as exc:
                    self.assertEqual(exc.code, "TARGET_NOT_REVOKED", state)
                try:
                    mg.exit_revoked({"wipe": True, "confirm_wipe": True}, drivers=workspace)
                    accepted += 1
                except mg.MigrateError as exc:
                    self.assertEqual(exc.code, "TARGET_NOT_REVOKED", state)
                self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), before)
                self.assertEqual(mf.load_manifest(Path(workspace["manifest_path"]))["challenge_state"], state)
        self.assertEqual(accepted, 0)

    def test_dl96_wipe_confirm_cleans_the_target_test_stack_from_revoked(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            asset = root / "promotable-stack"
            asset.mkdir()
            (asset / "row.txt").write_text("stack", encoding="utf-8")
            workspace = revoked_workspace(self, root, assets=[str(asset)])
            with self.assertRaises(mg.MigrateError) as caught:
                mg.exit_revoked({"wipe": True}, drivers=workspace)
            self.assertEqual(caught.exception.code, "WIPE_CONFIRM_REQUIRED")
            self.assertTrue(asset.exists())
            self.assertEqual(mf.load_manifest(Path(workspace["manifest_path"]))["challenge_state"], "REVOKED")
            result = mg.exit_revoked({"wipe": True, "confirm_wipe": True}, drivers=workspace)
            self.assertEqual(result["mode"], "wipe")
            self.assertEqual(result["challenge_state"], "clean")
            self.assertFalse(asset.exists())
            self.assertIn(str(Path(workspace["authority_root"]) / "revoke-receipt.json"), result["removed"])
            self.assertFalse((Path(workspace["authority_root"]) / "revoke-receipt.json").exists())
            self.assertFalse((Path(workspace["authority_root"]) / "revoke-secret.json").exists())
            document = mf.load_manifest(Path(workspace["manifest_path"]))
            self.assertEqual(document["challenge_state"], "clean")
            self.assertIsNone(document.get("target_revoke"))
            self.assertIsNone(document.get("source_grant_key_sha256"))
            self.assertEqual(document["generation"], 5)
            self.assertEqual(mf.target_revoke_residue_total(document), 0)

    def test_dl96_wipe_refuses_an_incomplete_target_revoke(self):
        for state in ("revoking", "revoke_pending", "revoke_unfreezing"):
            with tempfile.TemporaryDirectory() as tmp:
                workspace = prepared_workspace(self, tmp, challenge_state=state)
                secret = Path(workspace["authority_root"]) / "revoke-secret.json"
                secret.write_text("keep", encoding="utf-8")
                before = Path(workspace["manifest_path"]).read_bytes()
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.exit_revoked({"wipe": True, "confirm_wipe": True}, drivers=workspace)
                self.assertEqual(caught.exception.code, "TARGET_REVOKE_INCOMPLETE", state)
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.exit_revoked({"abandon": True}, drivers=workspace)
                self.assertEqual(caught.exception.code, "TARGET_REVOKE_INCOMPLETE", state)
                self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), before)
                self.assertTrue(secret.exists())

    def test_dl96_dir_sync_failure_withholds_the_receipt_and_blocks_both_exits(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = prepared_workspace(self, tmp)
            mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=workspace)

            def fail_after_replace(path):
                if mf.load_manifest(Path(workspace["manifest_path"]))["challenge_state"] == "PENDING":
                    return mf.fsync_dir(path)
                raise OSError("dir sync failed")

            with self.assertRaises(mg.MigrateError) as caught:
                mg.revoke_cutover({}, drivers=dict(workspace, dir_sync=fail_after_replace))
            # Settled manifest contract: the post-replace parent sync failure is MANIFEST_DIR_SYNC_PENDING.
            self.assertEqual(caught.exception.code, "MANIFEST_DIR_SYNC_PENDING")
            document = mf.load_manifest(Path(workspace["manifest_path"]))
            self.assertEqual(document["challenge_state"], "REVOKED")
            receipt = Path(workspace["authority_root"]) / "revoke-receipt.json"
            self.assertFalse(receipt.exists())
            self.assertTrue(mf.pending_sync(Path(workspace["manifest_path"])))
            before = Path(workspace["manifest_path"]).read_bytes()
            first = document["target_revoke"]
            with self.assertRaises(mg.MigrateError) as caught:
                mg.exit_revoked({"wipe": True, "confirm_wipe": True}, drivers=workspace)
            self.assertEqual(caught.exception.code, "TARGET_REVOKE_INCOMPLETE")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.exit_revoked({"abandon": True}, drivers=workspace)
            self.assertEqual(caught.exception.code, "TARGET_REVOKE_INCOMPLETE")
            self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), before)
            self.assertFalse(receipt.exists())
            reissued = mg.revoke_cutover({}, drivers=workspace)
            self.assertTrue(reissued["reissued"])
            self.assertEqual(reissued["challenge_state"], "REVOKED")
            self.assertEqual(reissued["revoke_commit"], first["revoke_commit"])
            self.assertFalse(reissued["bumped"])
            self.assertFalse(mf.pending_sync(Path(workspace["manifest_path"])))
            recovered = json.loads(receipt.read_text(encoding="utf-8"))
            self.assertEqual(recovered["revoke_commit"], first["revoke_commit"])
            self.assertEqual(mg.revoke_receipt_sha256(recovered), reissued["receipt_sha256"])
            self.assertEqual(mf.load_manifest(Path(workspace["manifest_path"]))["challenge_state"], "REVOKED")

    def test_dl96_exit_refuses_a_conflicting_active_grant_before_deletion(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            asset = root / "stack"
            asset.mkdir()
            workspace = revoked_workspace(self, root, assets=[str(asset)])
            path = Path(workspace["manifest_path"])
            document = json.loads(path.read_text(encoding="utf-8"))
            document["active_grant"] = {"grant_tx_id": "g-1"}
            path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            os.chmod(path, 0o600)
            info = mf.inspect_local_write_authority(
                workspace["manifest_path"], "wipe", read_only=True,
                authority_root=workspace["authority_root"], docker=workspace["docker"],
            )
            self.assertFalse(info["allowed"])
            before = path.read_bytes()
            with self.assertRaises(mg.MigrateError) as caught:
                mg.exit_revoked({"wipe": True, "confirm_wipe": True}, drivers=workspace)
            self.assertEqual(caught.exception.code, "AUTHORITY_STATE_BLOCKED")
            self.assertEqual(path.read_bytes(), before)
            self.assertTrue(asset.exists())
            self.assertTrue((Path(workspace["authority_root"]) / "revoke-receipt.json").exists())

    def test_dl96_failed_pending_commit_unlinks_the_new_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = prepared_workspace(self, tmp)
            mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=workspace)
            before = Path(workspace["manifest_path"]).read_bytes()

            def boom(*args, **kwargs):
                raise mf.AuthorityError("MANIFEST_DIR_SYNC_PENDING", "parent directory sync failed")

            with mock.patch.object(mf, "commit_target_revoked", side_effect=boom):
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.revoke_cutover({}, drivers=workspace)
            self.assertEqual(caught.exception.code, "MANIFEST_DIR_SYNC_PENDING")
            self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), before)
            self.assertFalse((Path(workspace["authority_root"]) / "revoke-receipt.json").exists())
            self.assertEqual(mf.load_manifest(Path(workspace["manifest_path"]))["challenge_state"], "PENDING")

    def test_dl96_receipt_is_published_only_after_revoked_is_durable(self):
        for crash in ("before_replace", "after_replace", "before_receipt"):
            with self.subTest(crash=crash), tempfile.TemporaryDirectory() as tmp:
                workspace = prepared_workspace(self, tmp)
                mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=workspace)
                manifest_path = Path(workspace["manifest_path"])
                receipt = Path(workspace["authority_root"]) / "revoke-receipt.json"

                class Killed(BaseException):
                    """Process death: no handler may run a compensation for it."""

                real_commit, real_write = mf.commit_target_revoked, mg.write_revoke_receipt
                observed = []

                def commit(*args, **kwargs):
                    self.assertFalse(receipt.exists())
                    if crash == "before_replace":
                        raise Killed()
                    staged = real_commit(*args, **kwargs)
                    if crash == "after_replace":
                        raise Killed()
                    return staged

                def write(root, document, **kwargs):
                    observed.append((mf.load_manifest(manifest_path)["challenge_state"],
                                     bool(mf.pending_sync(manifest_path))))
                    if crash == "before_receipt":
                        raise Killed()
                    return real_write(root, document, **kwargs)

                with mock.patch.object(mf, "commit_target_revoked", side_effect=commit), \
                        mock.patch.object(mg, "write_revoke_receipt", side_effect=write):
                    with self.assertRaises(Killed):
                        mg.revoke_cutover({}, drivers=workspace)
                self.assertFalse(receipt.exists())
                self.assertEqual(observed, [("REVOKED", False)] if crash == "before_receipt" else [])
                self.assertEqual(mf.load_manifest(manifest_path)["challenge_state"],
                                 "PENDING" if crash == "before_replace" else "REVOKED")
                result = mg.revoke_cutover({}, drivers=workspace)
                document = mf.load_manifest(manifest_path)
                self.assertEqual(document["challenge_state"], "REVOKED")
                self.assertEqual(document["generation"], 5)
                self.assertEqual(mg.revoke_receipt_sha256(json.loads(receipt.read_text(encoding="utf-8"))),
                                 document["target_revoke"]["receipt_sha256"])
                self.assertEqual(result["reissued"], crash != "before_replace")

    def test_dl96_interrupted_exits_resume_from_their_journal(self):
        for options in ({"abandon": True}, {"wipe": True, "confirm_wipe": True}):
            for crash in ("asset", "commit", "journal"):
                with self.subTest(options=options, crash=crash), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    asset = root / "stack"
                    asset.mkdir()
                    workspace = revoked_workspace(self, root, assets=[str(asset)])
                    authority = Path(workspace["authority_root"])
                    challenge = mf.load_manifest(Path(workspace["manifest_path"]))["target_prepare"]["challenge"]
                    target, name = {
                        "asset": (mg, "wipe_target_test_stack"),
                        "commit": (mf, "commit_target_clean"),
                        "journal": (mg, "_clear_target_exit_journal"),
                    }[crash]
                    real = getattr(target, name)

                    def failing(*args, **kwargs):
                        if crash == "asset":
                            real(*args, **kwargs)
                        raise OSError(28, "No space left on device") if crash == "commit" else mg.MigrateError(
                            "INJECTED", crash)

                    with mock.patch.object(target, name, side_effect=failing):
                        with self.assertRaises(mg.MigrateError) as caught:
                            mg.exit_revoked(options, drivers=workspace)
                    self.assertEqual(caught.exception.code,
                                     "TARGET_EXIT_COMMIT_FAILED" if crash == "commit" else "INJECTED")
                    self.assertTrue((authority / "target-exit.json").is_file())
                    self.assertFalse((authority / "revoke-receipt.json").exists())
                    other = {"abandon": True} if options.get("wipe") else {"wipe": True, "confirm_wipe": True}
                    with self.assertRaises(mg.MigrateError) as caught:
                        mg.exit_revoked(other, drivers=workspace)
                    self.assertEqual(caught.exception.code, "TARGET_EXIT_MODE_CONFLICT")
                    if crash != "journal":
                        with self.assertRaises(mg.MigrateError) as caught:
                            mg.revoke_cutover({}, drivers=workspace)
                        self.assertEqual(caught.exception.code, "TARGET_REVOKE_INCOMPLETE")
                    result = mg.exit_revoked(options, drivers=workspace)
                    self.assertTrue(result["resumed"])
                    document = mf.load_manifest(Path(workspace["manifest_path"]))
                    self.assertEqual(document["challenge_state"], "clean")
                    self.assertEqual(mg.target_revoke_history_challenges(document), [challenge])
                    self.assertEqual(asset.exists(), not options.get("wipe"))
                    for leftover in ("target-exit.json", "revoke-receipt.json", "revoke-secret.json"):
                        self.assertFalse((authority / leftover).exists(), leftover)

    def test_dl96_a_foreign_exit_journal_never_replaces_the_receipt_proof(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = revoked_workspace(self, tmp)
            authority = Path(workspace["authority_root"])
            journal = authority / "target-exit.json"
            journal.write_text(json.dumps({
                "schema": "mega2.target-exit.v1", "mode": "abandon",
                "binding": {"target_id": TARGET_ID, "challenge": "00" * 32, "revoke_commit": "11" * 32,
                            "receipt_sha256": "22" * 32},
            }), encoding="utf-8")
            os.chmod(journal, 0o600)
            (authority / "revoke-receipt.json").unlink()
            before = Path(workspace["manifest_path"]).read_bytes()
            with self.assertRaises(mg.MigrateError) as caught:
                mg.exit_revoked({"abandon": True}, drivers=workspace)
            self.assertEqual(caught.exception.code, "REVOKE_RECEIPT_REQUIRED")
            self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), before)

    def test_dl96_busy_dual_lock_refuses_revoke_before_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = prepared_workspace(self, tmp)
            mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=workspace)
            handles = mg.acquire_dual_locks(workspace["authority_root"], workspace["manifest_path"])
            try:
                before = Path(workspace["manifest_path"]).read_bytes()
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.revoke_cutover({}, drivers=workspace)
                self.assertEqual(caught.exception.code, "TARGET_LOCKS_BUSY")
                self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), before)
                self.assertFalse((Path(workspace["authority_root"]) / "revoke-receipt.json").exists())
            finally:
                mg.release_dual_locks(handles)

    def test_dl96_receipt_mode_and_schema_are_enforced_on_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = revoked_workspace(self, tmp)
            receipt_path = Path(workspace["authority_root"]) / "revoke-receipt.json"
            os.chmod(receipt_path, 0o644)
            with self.assertRaises(mg.MigrateError) as caught:
                mg.read_revoke_receipt(workspace["authority_root"])
            self.assertEqual(caught.exception.code, "REVOKE_RECEIPT_PERMISSION_DENIED")
            os.chmod(receipt_path, 0o600)
            payload = json.loads(receipt_path.read_text(encoding="utf-8"))
            payload["schema"] = "other"
            receipt_path.write_text(json.dumps(payload), encoding="utf-8")
            os.chmod(receipt_path, 0o600)
            with self.assertRaises(mg.MigrateError) as caught:
                mg.read_revoke_receipt(workspace["authority_root"])
            self.assertEqual(caught.exception.code, "REVOKE_RECEIPT_REQUIRED")
            self.assertEqual(mf.load_manifest(Path(workspace["manifest_path"]))["challenge_state"], "REVOKED")

    def test_dl96_public_clis_are_open_post_127_and_wipe_flags_are_registered(self):
        private = isolate_cli_env(self)
        self.assertTrue(mg.MIGRATE_TARGET_CLI_OPEN)
        self.assertTrue(mg.MIGRATE_REVOKE_CUTOVER_CLI_OPEN)
        self.assertTrue(mg.MIGRATE_CUTOVER_CLI_OPEN)
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(mg.migrate_cli(["revoke-cutover"], out=out, err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "REVOKE_TARGET_REQUIRED")
        self.assertNotIn("MIGRATE_REVOKE_CUTOVER_NOT_YET_ENABLED", err.getvalue())
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(mg.migrate_cli(["revoke-cutover", "--wipe", "--confirm-wipe"], out=out, err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "REVOKE_TARGET_REQUIRED")
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(mg.migrate_cli(["prepare-target", "--abandon"], out=out, err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "REVOKE_TARGET_REQUIRED")
        self.assertNotIn("MIGRATE_TARGET_NOT_YET_ENABLED", err.getvalue())
        out, err = io.StringIO(), io.StringIO()
        # Standalone `migrate cutover` is the one entry that stays unwired post-127.
        self.assertEqual(mg.migrate_cli(["cutover"], out=out, err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_ENTRY_UNWIRED")
        self.assertFalse(mg.migrate_gate_state()["migrate cutover"])
        self.assertEqual(out.getvalue(), "")
        with mock.patch.object(mg, "MIGRATE_REVOKE_CUTOVER_CLI_OPEN", False):
            closed_err = io.StringIO()
            self.assertEqual(mg.migrate_cli(["revoke-cutover"], out=io.StringIO(), err=closed_err), 2)
        self.assertEqual(
            json.loads(closed_err.getvalue())["error"]["code"], "MIGRATE_REVOKE_CUTOVER_NOT_YET_ENABLED",
        )
        self.assertEqual(sorted(path.name for path in private.iterdir()), [])
        parsed = mg.parse_migrate_args(["prepare-target", "--abandon"])
        self.assertTrue(parsed["abandon"])
        parsed = mg.parse_migrate_args(["revoke-cutover", "--wipe", "--confirm-wipe"])
        self.assertTrue(parsed["wipe"] and parsed["confirm_wipe"])
        from deploy_local.py import app
        self.assertEqual(app.MIGRATE_FLAGS["revoke-cutover"]["--abandon"], "flag")
        self.assertEqual(app.MIGRATE_FLAGS["revoke-cutover"]["--wipe"], "flag")
        self.assertEqual(app.MIGRATE_FLAGS["revoke-cutover"]["--confirm-wipe"], "flag")

    def test_dl70_revoke_cutover_abandon_flag_dispatches_via_app_and_cli(self):
        from deploy_local.py import app
        self.assertEqual(
            app._parse_lifecycle(["migrate", "revoke-cutover", "--abandon"]),
            ("MIGRATE_REVOKE_CUTOVER_NOT_YET_ENABLED", None),
        )
        with tempfile.TemporaryDirectory() as tmp:
            workspace = prepared_workspace(self, tmp)
            mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=workspace)
            out, err = io.StringIO(), io.StringIO()
            self.assertEqual(
                mg.revoke_cutover_command({"abandon": True}, drivers=workspace, out=out, err=err),
                2,
            )
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "TARGET_NOT_REVOKED")
            mg.revoke_cutover({}, drivers=workspace)
            out, err = io.StringIO(), io.StringIO()
            self.assertEqual(
                mg.revoke_cutover_command({"abandon": True}, drivers=workspace, out=out, err=err),
                0,
                err.getvalue(),
            )
            result = json.loads(out.getvalue())
            self.assertEqual(result["challenge_state"], "clean")


class D151RevokeHistoryTests(unittest.TestCase):
    """DL-151: `revoke_history` keeps the receipt-bound original `challenge` after both exits."""

    def test_dl151_abandon_keeps_the_original_challenge_in_revoke_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = prepared_workspace(self, tmp)
            prepared = mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=workspace)
            mg.revoke_cutover({}, drivers=workspace)
            mg.prepare_target({"abandon": True}, drivers=workspace)
            document = mf.load_manifest(Path(workspace["manifest_path"]))
            self.assertEqual(document["challenge_state"], "clean")
            self.assertIsNone(document["target_prepare"])
            self.assertEqual(mf.revoke_history_original_challenge(document), prepared["challenge"])
            history = mg.target_revoke_history(document)
            self.assertEqual(len(history), 1)
            self.assertEqual(history[0]["challenge"], prepared["challenge"])
            self.assertEqual(history[0]["mode"], "abandon")
            self.assertEqual(history[0]["seq"], 1)
            self.assertTrue(history[0]["at"])
            self.assertTrue(mg.assert_revoke_history_keeps_challenge(document, prepared["challenge"]))
            self.assertFalse((Path(workspace["authority_root"]) / "revoke-receipt.json").exists())
            self.assertFalse((Path(workspace["authority_root"]) / "revoke-secret.json").exists())

    def test_dl151_wipe_keeps_the_original_challenge_in_revoke_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = revoked_workspace(self, tmp)
            before = mf.load_manifest(Path(workspace["manifest_path"]))
            original = before["target_prepare"]["challenge"]
            mg.exit_revoked({"wipe": True, "confirm_wipe": True}, drivers=workspace)
            document = mf.load_manifest(Path(workspace["manifest_path"]))
            self.assertEqual(document["challenge_state"], "clean")
            self.assertEqual(mf.revoke_history_original_challenge(document), original)
            history = mg.target_revoke_history(document)
            self.assertEqual([entry["mode"] for entry in history], ["wipe"])
            self.assertEqual(history[0]["challenge"], original)
            self.assertEqual(history[0]["revoke_commit"], before["target_revoke"]["revoke_commit"])
            self.assertEqual(mg.target_revoke_history_challenges(document), [original])

    def test_dl151_history_appends_across_two_exit_cycles(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = prepared_workspace(self, tmp)
            first = mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=workspace)
            mg.revoke_cutover({}, drivers=workspace)
            mg.prepare_target({"abandon": True}, drivers=workspace)
            second = mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=workspace)
            self.assertNotEqual(second["challenge"], first["challenge"])
            mg.revoke_cutover({}, drivers=workspace)
            mg.exit_revoked({"wipe": True, "confirm_wipe": True}, drivers=workspace)
            document = mf.load_manifest(Path(workspace["manifest_path"]))
            history = mg.target_revoke_history(document)
            self.assertEqual([entry["challenge"] for entry in history], [first["challenge"], second["challenge"]])
            self.assertEqual([entry["seq"] for entry in history], [1, 2])
            self.assertEqual([entry["mode"] for entry in history], ["abandon", "wipe"])
            self.assertEqual(mf.revoke_history_original_challenge(document), first["challenge"])

    def test_dl151_missing_or_mutated_challenge_refuses_before_any_deletion(self):
        for mode in ({"abandon": True}, {"wipe": True, "confirm_wipe": True}):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                asset = root / "stack"
                asset.mkdir()
                workspace = revoked_workspace(self, root, assets=[str(asset)])
                path = Path(workspace["manifest_path"])
                document = mf.load_manifest(path)
                document["target_prepare"] = {"target_id": TARGET_ID}
                path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
                os.chmod(path, 0o600)
                before = path.read_bytes()
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.exit_revoked(mode, drivers=workspace)
                self.assertEqual(caught.exception.code, "REVOKE_HISTORY_MISSING")
                self.assertEqual(path.read_bytes(), before)
                self.assertTrue((Path(workspace["authority_root"]) / "revoke-receipt.json").exists())
                self.assertTrue((Path(workspace["authority_root"]) / "revoke-secret.json").exists())
                self.assertTrue(asset.exists())

            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                asset = root / "stack"
                asset.mkdir()
                workspace = revoked_workspace(self, root, assets=[str(asset)])
                path = Path(workspace["manifest_path"])
                document = json.loads(path.read_text(encoding="utf-8"))
                original = document["target_prepare"]["challenge"]
                document["target_prepare"]["challenge"] = ("0" if original[0] != "0" else "1") + original[1:]
                path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
                os.chmod(path, 0o600)
                before = path.read_bytes()
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.exit_revoked(mode, drivers=workspace)
                self.assertEqual(caught.exception.code, "REVOKE_RECEIPT_MISMATCH")
                self.assertEqual(path.read_bytes(), before)
                self.assertTrue((Path(workspace["authority_root"]) / "revoke-receipt.json").exists())
                self.assertTrue(asset.exists())
                self.assertEqual(mf.load_manifest(path)["challenge_state"], "REVOKED")

    def test_dl151_malformed_history_refuses_before_wipe(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            asset = root / "stack"
            asset.mkdir()
            workspace = revoked_workspace(self, root, assets=[str(asset)])
            path = Path(workspace["manifest_path"])
            document = json.loads(path.read_text(encoding="utf-8"))
            document["revoke_history"] = [None]
            path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            os.chmod(path, 0o600)
            before = path.read_bytes()
            with self.assertRaises(mg.MigrateError) as caught:
                mg.exit_revoked({"wipe": True, "confirm_wipe": True}, drivers=workspace)
            self.assertEqual(caught.exception.code, "REVOKE_HISTORY_INVALID")
            self.assertEqual(path.read_bytes(), before)
            self.assertTrue((Path(workspace["authority_root"]) / "revoke-receipt.json").exists())
            self.assertTrue(asset.exists())

    def test_dl151_public_clis_are_open_post_127(self):
        private = isolate_cli_env(self)
        self.assertTrue(mg.MIGRATE_TARGET_CLI_OPEN)
        self.assertTrue(mg.MIGRATE_REVOKE_CUTOVER_CLI_OPEN)
        self.assertTrue(mg.MIGRATE_CUTOVER_CLI_OPEN)
        self.assertTrue(mg.MIGRATE_AUTHORIZE_CUTOVER_CLI_OPEN)
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(mg.migrate_cli(["prepare-target", "--abandon"], out=out, err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "REVOKE_TARGET_REQUIRED")
        self.assertNotIn("MIGRATE_TARGET_NOT_YET_ENABLED", err.getvalue())
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(mg.migrate_cli(["revoke-cutover", "--wipe", "--confirm-wipe"], out=out, err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "REVOKE_TARGET_REQUIRED")
        self.assertNotIn("MIGRATE_REVOKE_CUTOVER_NOT_YET_ENABLED", err.getvalue())
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(mg.migrate_cli(["authorize-cutover"], out=out, err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "CUTOVER_GRANT_REQUIRED")
        self.assertNotIn("MIGRATE_CUTOVER_NOT_YET_ENABLED", err.getvalue())
        self.assertEqual(out.getvalue(), "")
        for argv, flag, closed_code in (
            (["prepare-target", "--abandon"], "MIGRATE_TARGET_CLI_OPEN", "MIGRATE_TARGET_NOT_YET_ENABLED"),
            (["revoke-cutover", "--wipe", "--confirm-wipe"], "MIGRATE_REVOKE_CUTOVER_CLI_OPEN",
             "MIGRATE_REVOKE_CUTOVER_NOT_YET_ENABLED"),
            (["authorize-cutover"], "MIGRATE_AUTHORIZE_CUTOVER_CLI_OPEN", "MIGRATE_CUTOVER_NOT_YET_ENABLED"),
        ):
            with mock.patch.object(mg, flag, False):
                closed_err = io.StringIO()
                self.assertEqual(mg.migrate_cli(argv, out=io.StringIO(), err=closed_err), 2, argv)
            self.assertEqual(json.loads(closed_err.getvalue())["error"]["code"], closed_code, argv)
        self.assertEqual(sorted(path.name for path in private.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
