"""DL-54: Stage 3 resync, PENDING to committing, one-way unlink, TTL exemption."""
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
from deploy_local.py import manifest as mf
from deploy_local.py import migrator as mg

SEED = bytes(range(32))
ISSUED = datetime(2026, 12, 17, 8, 0, 0, tzinfo=timezone.utc)
EXPIRES = ISSUED + timedelta(seconds=3600)
CHALLENGE = "ab" * 32
SECRET = "12" * 32
NOW = ISSUED + timedelta(minutes=5)
PROMOTABLE = "promotable-a"


def stamp(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def grant_receipt(**overrides):
    receipt = {
        "grant_tx_id": "grant-0001",
        "source_deployment_id": "dep-src",
        "source_generation": 4,
        "target_id": "target-0001",
        "target_challenge": CHALLENGE,
        "revoke_commit": "cd" * 64,
        "freeze_seq": 2,
        "final_snapshot_sha256": "ef" * 64,
        "issued_at_utc": stamp(ISSUED),
        "expires_at_utc": stamp(EXPIRES),
    }
    receipt.update(overrides)
    return mg.sign_cutover_grant(SEED, receipt)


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


def stage3_workspace(testcase, root, *, state="PENDING", authority_tx_id=4, generation=2, schema=False):
    authority = Path(root) / "secrets" / "mega2"
    authority.mkdir(mode=0o700, parents=True)
    receipt = grant_receipt()
    binding = mg.cutover_binding_from(receipt, promotable_id=PROMOTABLE)
    if schema:
        document = mf.new_manifest("dep-tgt", "mega2", str(authority), generation=generation,
                                   challenge_state=state)
        document["authority_tx_id"] = authority_tx_id
        document["cutover_binding"] = binding
        document["target_prepare"] = {
            "target_id": "target-0001",
            "challenge": CHALLENGE,
            "source_grant_key_sha256": "ab" * 32,
        }
    else:
        document = {
            "manifest_version": 1,
            "project": "mega2",
            "deployment_id": "dep-tgt",
            "generation": generation,
            "authority_tx_id": authority_tx_id,
            "challenge_state": state,
            "active_grant": None,
            "cutover_binding": binding,
            "target_prepare": {
                "target_id": "target-0001",
                "challenge": CHALLENGE,
                "source_grant_key_sha256": "ab" * 32,
            },
        }
    path = authority / mf.MANIFEST_NAME
    path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)
    mg.write_revoke_secret(authority, revoke_secret=SECRET, target_id="target-0001", challenge=CHALLENGE)
    docker = provision_write_authority(testcase, authority, document["deployment_id"])
    return {
        "docker": docker,
        "manifest_path": str(path),
        "authority_root": str(authority),
        "receipt": receipt,
        "secret": authority / mg.REVOKE_SECRET_NAME,
    }


class D54Stage3Tests(unittest.TestCase):
    """DL-54: committing sync, unlink order, replace failure and TTL exemption."""

    def test_dl54_stage3_restart_resyncs_before_irreversible_work(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = stage3_workspace(self, tmp)
            seen = []

            def sync_fn(path, document, dir_sync=None, replace=os.replace):
                # A restart re-syncs the durable bytes (document is None) instead of rewriting them.
                state = document if document is not None else mf.load_manifest(Path(path))
                seen.append(str(state.get("challenge_state")))
                rewrites.append(document is not None)
                return mf.sync_manifest_durable(path, document, dir_sync=dir_sync, replace=replace)

            rewrites = []
            mg.enter_stage3(workspace["manifest_path"], workspace["authority_root"], workspace["receipt"],
                            now=NOW, promotable_id=PROMOTABLE, sync=sync_fn, docker=workspace["docker"])
            mg.enter_stage3(workspace["manifest_path"], workspace["authority_root"], workspace["receipt"],
                            now=EXPIRES + timedelta(hours=2), promotable_id=PROMOTABLE, sync=sync_fn, docker=workspace["docker"])
            self.assertEqual(seen, ["committing", "committing"])
            self.assertEqual(rewrites, [True, False])
            loaded = mf.load_manifest(Path(workspace["manifest_path"]))
            self.assertEqual(loaded["authority_tx_id"], 5)
            self.assertEqual(loaded["generation"], 2)
            self.assertFalse(workspace["secret"].exists())

    def test_dl54_authority_tx_and_committing_sync_precede_unlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = stage3_workspace(self, tmp)
            order = []

            def sync_fn(path, document, dir_sync=None, replace=os.replace):
                order.append(("sync", int(document.get("authority_tx_id") or 0), document.get("challenge_state")))
                return mf.sync_manifest_durable(path, document, dir_sync=dir_sync, replace=replace)

            def unlink(path):
                loaded = mf.load_manifest(Path(workspace["manifest_path"]))
                order.append(("unlink", int(loaded.get("authority_tx_id") or 0), loaded.get("challenge_state")))
                os.unlink(path)

            result = mg.enter_stage3(workspace["manifest_path"], workspace["authority_root"], workspace["receipt"],
                                     now=NOW, promotable_id=PROMOTABLE, sync=sync_fn, unlink=unlink, docker=workspace["docker"])
            self.assertEqual(order[0], ("sync", 5, "committing"))
            self.assertEqual(order[1], ("unlink", 5, "committing"))
            violations = int(order[0][1] != 5) + int(order[0][2] != "committing")
            self.assertEqual(violations, 0)
            self.assertEqual(result["authority_tx_id"], 5)
            self.assertFalse(result["revoke_secret"])
            self.assertEqual(result["generation"], 2)

    def test_dl54_pending_replace_failure_keeps_revoke_secret(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = stage3_workspace(self, tmp)
            before = Path(workspace["manifest_path"]).read_bytes()

            def failing_replace(src, dst):
                raise OSError("replace failed")

            with self.assertRaises(mg.MigrateError) as caught:
                mg.enter_stage3(workspace["manifest_path"], workspace["authority_root"], workspace["receipt"],
                                now=NOW, promotable_id=PROMOTABLE, replace=failing_replace, docker=workspace["docker"])
            self.assertEqual(caught.exception.code, "STAGE3_REPLACE_FAILED")
            self.assertTrue(workspace["secret"].is_file())
            self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), before)
            self.assertFalse(mf.pending_sync(Path(workspace["manifest_path"])))
            self.assertEqual(mf.load_manifest(Path(workspace["manifest_path"]))["challenge_state"], "PENDING")

    def test_dl54_pending_replace_failure_still_allows_revoke(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = stage3_workspace(self, tmp)

            def failing_replace(src, dst):
                raise OSError("replace failed")

            with self.assertRaises(mg.MigrateError):
                mg.enter_stage3(workspace["manifest_path"], workspace["authority_root"], workspace["receipt"],
                                now=NOW, promotable_id=PROMOTABLE, replace=failing_replace, docker=workspace["docker"])
            result = mg.revoke_cutover({}, drivers=workspace)
            self.assertEqual(result["challenge_state"], "REVOKED")
            self.assertFalse(result["bumped"])
            self.assertTrue(workspace["secret"].is_file())

    def test_dl54_committing_blocks_revoke_cutover(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = stage3_workspace(self, tmp)
            entered = mg.enter_stage3(workspace["manifest_path"], workspace["authority_root"], workspace["receipt"],
                                     now=NOW, promotable_id=PROMOTABLE, docker=workspace["docker"])
            self.assertEqual(entered["challenge_state"], "committing")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.revoke_cutover({}, drivers=workspace)
            self.assertEqual(caught.exception.code, "CUTOVER_COMMITTED")
            self.assertEqual(mf.load_manifest(Path(workspace["manifest_path"]))["challenge_state"], "committing")

    def test_dl54_committing_unlinks_revoke_secret_one_way(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = stage3_workspace(self, tmp)
            mg.enter_stage3(workspace["manifest_path"], workspace["authority_root"], workspace["receipt"],
                            now=NOW, promotable_id=PROMOTABLE, docker=workspace["docker"])
            self.assertFalse(workspace["secret"].exists())
            again = mg.enter_stage3(workspace["manifest_path"], workspace["authority_root"], workspace["receipt"],
                                    now=EXPIRES + timedelta(days=1), promotable_id=PROMOTABLE, docker=workspace["docker"])
            self.assertTrue(again["ttl_exempt"])
            self.assertFalse(workspace["secret"].exists())
            self.assertEqual(again["authority_tx_id"], 5)

    def test_dl54_matching_reentry_is_exempt_from_grant_expired(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = stage3_workspace(self, tmp)
            with self.assertRaises(mg.MigrateError) as caught:
                mg.enter_stage3(workspace["manifest_path"], workspace["authority_root"], workspace["receipt"],
                                now=EXPIRES + timedelta(seconds=1), promotable_id=PROMOTABLE, docker=workspace["docker"])
            self.assertEqual(caught.exception.code, "GRANT_EXPIRED")
            self.assertTrue(workspace["secret"].is_file())
            self.assertEqual(mf.load_manifest(Path(workspace["manifest_path"]))["challenge_state"], "PENDING")
            mg.enter_stage3(workspace["manifest_path"], workspace["authority_root"], workspace["receipt"],
                            now=NOW, promotable_id=PROMOTABLE, docker=workspace["docker"])
            exempt = mg.enter_stage3(workspace["manifest_path"], workspace["authority_root"], workspace["receipt"],
                                     now=EXPIRES + timedelta(days=3), promotable_id=PROMOTABLE, docker=workspace["docker"])
            self.assertTrue(exempt["ttl_exempt"])
            self.assertEqual(exempt["authority_tx_id"], 5)
            self.assertEqual(mf.load_manifest(Path(workspace["manifest_path"]))["challenge_state"], "committing")

    def test_dl54_mismatched_reentry_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = stage3_workspace(self, tmp, state="committing", authority_tx_id=5)
            before = Path(workspace["manifest_path"]).read_bytes()
            bad = grant_receipt(grant_tx_id="grant-other")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.enter_stage3(workspace["manifest_path"], workspace["authority_root"], bad,
                                now=NOW, promotable_id=PROMOTABLE, docker=workspace["docker"])
            self.assertEqual(caught.exception.code, "GRANT_CONFLICT")
            self.assertIn("grant_tx_id", caught.exception.message)
            self.assertTrue(workspace["secret"].is_file())
            self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), before)

    def test_dl54_revoked_target_cannot_enter_stage3(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = stage3_workspace(self, tmp, state="REVOKED")
            before = Path(workspace["manifest_path"]).read_bytes()
            with self.assertRaises(mg.MigrateError) as caught:
                mg.enter_stage3(workspace["manifest_path"], workspace["authority_root"], workspace["receipt"],
                                now=NOW, promotable_id=PROMOTABLE, docker=workspace["docker"])
            self.assertEqual(caught.exception.code, "TARGET_REVOKED")
            self.assertTrue(workspace["secret"].is_file())
            self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), before)

    def test_dl54_busy_locks_refuse_stage3(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = stage3_workspace(self, tmp)
            handles = mg.acquire_dual_locks(workspace["authority_root"], workspace["manifest_path"])
            try:
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.enter_stage3(workspace["manifest_path"], workspace["authority_root"], workspace["receipt"],
                                    now=NOW, promotable_id=PROMOTABLE, docker=workspace["docker"])
                self.assertEqual(caught.exception.code, "TARGET_LOCKS_BUSY")
                self.assertTrue(workspace["secret"].is_file())
                self.assertEqual(mf.load_manifest(Path(workspace["manifest_path"]))["challenge_state"], "PENDING")
            finally:
                mg.release_dual_locks(handles)

    def test_dl54_broken_signature_does_not_unlink_on_reentry(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = stage3_workspace(self, tmp, state="committing", authority_tx_id=5)
            broken = dict(workspace["receipt"])
            broken["signature_hex"] = "00" * 64
            before = Path(workspace["manifest_path"]).read_bytes()
            with self.assertRaises(mg.MigrateError) as caught:
                mg.enter_stage3(workspace["manifest_path"], workspace["authority_root"], broken,
                                now=EXPIRES + timedelta(days=1), promotable_id=PROMOTABLE, docker=workspace["docker"])
            self.assertEqual(caught.exception.code, "GRANT_SIGNATURE_INVALID")
            self.assertTrue(workspace["secret"].is_file())
            self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), before)

    def test_dl54_committed_matching_reentry_is_ttl_exempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = stage3_workspace(self, tmp, state="COMMITTED", authority_tx_id=5)
            workspace["secret"].unlink()
            result = mg.enter_stage3(workspace["manifest_path"], workspace["authority_root"], workspace["receipt"],
                                     now=EXPIRES + timedelta(days=2), promotable_id=PROMOTABLE, docker=workspace["docker"])
            self.assertTrue(result["ttl_exempt"])
            self.assertEqual(result["challenge_state"], "COMMITTED")
            self.assertEqual(result["authority_tx_id"], 5)
            self.assertEqual(result["generation"], 2)
            self.assertFalse(workspace["secret"].exists())

    def test_dl54_schema_restart_resyncs_without_second_increment(self):
        for state in ("committing", "COMMITTED"):
            with tempfile.TemporaryDirectory() as tmp:
                workspace = stage3_workspace(self, tmp, state=state, authority_tx_id=5, schema=True)
                seen = []

                def sync_fn(path, document, dir_sync=None, replace=os.replace):
                    seen.append(document)
                    return mf.sync_manifest_durable(path, document, dir_sync=dir_sync, replace=replace)

                result = mg.enter_stage3(workspace["manifest_path"], workspace["authority_root"],
                                         workspace["receipt"], now=EXPIRES + timedelta(days=1),
                                         promotable_id=PROMOTABLE, sync=sync_fn, docker=workspace["docker"])
                self.assertEqual(seen, [None])
                self.assertEqual(result["authority_tx_id"], 5)
                self.assertEqual(result["generation"], 2)
                self.assertFalse(workspace["secret"].exists())
                self.assertEqual(mf.load_manifest(Path(workspace["manifest_path"]))["challenge_state"], state)

    def test_dl54_schema_crash_before_unlink_restarts_in_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = stage3_workspace(self, tmp, schema=True)

            def crash(_path):
                raise KeyboardInterrupt

            with self.assertRaises(KeyboardInterrupt):
                mg.enter_stage3(workspace["manifest_path"], workspace["authority_root"], workspace["receipt"],
                                now=NOW, promotable_id=PROMOTABLE, unlink=crash, docker=workspace["docker"])
            self.assertEqual(mf.load_manifest(Path(workspace["manifest_path"]))["authority_tx_id"], 5)
            self.assertTrue(workspace["secret"].exists())
            order = []

            def sync_fn(path, document, dir_sync=None, replace=os.replace):
                order.append(("resync", document))
                return mf.sync_manifest_durable(path, document, dir_sync=dir_sync, replace=replace)

            def unlink(path):
                order.append(("unlink", mf.load_manifest(Path(workspace["manifest_path"]))["authority_tx_id"]))
                os.unlink(path)

            result = mg.enter_stage3(workspace["manifest_path"], workspace["authority_root"], workspace["receipt"],
                                     now=EXPIRES + timedelta(days=2), promotable_id=PROMOTABLE,
                                     sync=sync_fn, unlink=unlink, docker=workspace["docker"])
            self.assertEqual(order, [("resync", None), ("unlink", 5)])
            self.assertEqual(result["authority_tx_id"], 5)
            self.assertFalse(workspace["secret"].exists())

    def test_dl54_schema_directory_sync_failure_resumes_without_bump(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = stage3_workspace(self, tmp, schema=True)

            def fail_sync(_path):
                raise OSError("directory sync failed")

            with self.assertRaises(mg.MigrateError) as caught:
                mg.enter_stage3(workspace["manifest_path"], workspace["authority_root"], workspace["receipt"],
                                now=NOW, promotable_id=PROMOTABLE, dir_sync=fail_sync, docker=workspace["docker"])
            self.assertEqual(caught.exception.code, "STAGE3_SYNC_PENDING")
            self.assertEqual(mf.load_manifest(Path(workspace["manifest_path"]))["authority_tx_id"], 5)
            self.assertTrue(workspace["secret"].exists())
            result = mg.enter_stage3(workspace["manifest_path"], workspace["authority_root"], workspace["receipt"],
                                     now=EXPIRES + timedelta(days=1), promotable_id=PROMOTABLE, docker=workspace["docker"])
            self.assertEqual(result["authority_tx_id"], 5)
            self.assertFalse(workspace["secret"].exists())
            self.assertFalse(mf.pending_sync(Path(workspace["manifest_path"])))

    def test_dl54_schema_replace_failure_allows_revoke(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = stage3_workspace(self, tmp, schema=True)
            before = Path(workspace["manifest_path"]).read_bytes()
            with mock.patch.object(mf.os, "replace", side_effect=OSError("replace failed")):
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.enter_stage3(workspace["manifest_path"], workspace["authority_root"], workspace["receipt"],
                                    now=NOW, promotable_id=PROMOTABLE, docker=workspace["docker"])
                self.assertEqual(caught.exception.code, "STAGE3_REPLACE_FAILED")
            self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), before)
            self.assertTrue(workspace["secret"].exists())
            self.assertFalse(mf.pending_sync(Path(workspace["manifest_path"])))
            result = mg.revoke_cutover({}, drivers=workspace)
            self.assertEqual(result["challenge_state"], "REVOKED")
            self.assertFalse(result["bumped"])

    def test_dl54_orphaned_pending_marker_recovers_on_both_exits(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = stage3_workspace(self, Path(tmp) / "a", schema=True)
            mf._write_pending_marker(Path(first["manifest_path"]))
            result = mg.enter_stage3(first["manifest_path"], first["authority_root"], first["receipt"],
                                     now=NOW, promotable_id=PROMOTABLE, docker=first["docker"])
            self.assertEqual(result["authority_tx_id"], 5)
            self.assertFalse(first["secret"].exists())
            second = stage3_workspace(self, Path(tmp) / "b", schema=True)
            mf._write_pending_marker(Path(second["manifest_path"]))
            revoked = mg.revoke_cutover({}, drivers=second)
            self.assertEqual(revoked["challenge_state"], "REVOKED")
            self.assertFalse(mf.pending_sync(Path(second["manifest_path"])))
            self.assertTrue(second["secret"].exists())

    def test_dl54_cross_root_restart_cannot_remove_another_secret(self):
        with tempfile.TemporaryDirectory() as tmp:
            left = stage3_workspace(self, Path(tmp) / "a", state="committing", authority_tx_id=5)
            right = stage3_workspace(self, Path(tmp) / "b")
            secret_path = Path(right["secret"])
            document = json.loads(secret_path.read_text(encoding="utf-8"))
            document["target_id"] = "target-b"
            secret_path.write_text(json.dumps(document), encoding="utf-8")
            secret_path.chmod(0o600)
            before_left = Path(left["secret"]).read_bytes()
            before_right = secret_path.read_bytes()
            with self.assertRaises(mg.MigrateError) as caught:
                mg.enter_stage3(left["manifest_path"], right["authority_root"], left["receipt"],
                                now=NOW, promotable_id=PROMOTABLE, docker=left["docker"])
            self.assertEqual(caught.exception.code, "AUTHORITY_CONFLICT")
            self.assertEqual(Path(left["secret"]).read_bytes(), before_left)
            self.assertEqual(secret_path.read_bytes(), before_right)

    def test_dl54_forward_secret_mismatch_fails_before_resync(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = stage3_workspace(self, tmp, state="committing", authority_tx_id=5, schema=True)
            before = Path(workspace["manifest_path"]).read_bytes()
            secret_path = Path(workspace["secret"])
            document = json.loads(secret_path.read_text(encoding="utf-8"))
            document["challenge"] = "ff" * 32
            secret_path.write_text(json.dumps(document), encoding="utf-8")
            secret_path.chmod(0o600)
            with self.assertRaises(mg.MigrateError) as caught:
                mg.enter_stage3(workspace["manifest_path"], workspace["authority_root"], workspace["receipt"],
                                now=EXPIRES + timedelta(days=1), promotable_id=PROMOTABLE, docker=workspace["docker"])
            self.assertEqual(caught.exception.code, "REVOKE_SECRET_MISMATCH")
            self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), before)
            self.assertTrue(workspace["secret"].exists())

    def test_dl54_cutover_clis_have_fixed_outcomes_open_and_closed(self):
        expectations = (
            (["authorize-cutover"], "MIGRATE_AUTHORIZE_CUTOVER_CLI_OPEN", "CUTOVER_GRANT_REQUIRED"),
            (["import", "--intent=cutover", "/nonexistent.tar"], "MIGRATE_CUTOVER_CLI_OPEN",
             "CUTOVER_BUNDLE_REQUIRED"),
        )
        for argv, flag, opened in expectations:
            self.assertIs(getattr(mg, flag), True, flag)
            for value, expected in ((True, opened), (False, "MIGRATE_CUTOVER_NOT_YET_ENABLED")):
                err = io.StringIO()
                with mock.patch.object(mg, flag, value):
                    self.assertEqual(mg.migrate_cli(argv, out=io.StringIO(), err=err), 2, argv)
                self.assertEqual(json.loads(err.getvalue())["error"]["code"], expected, (argv, value))
        err = io.StringIO()
        self.assertEqual(mg.migrate_cli(["cutover"], out=io.StringIO(), err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_ENTRY_UNWIRED")
        self.assertEqual(mg.DEFAULT_DISPATCH["migrate import cutover"], mg.cutover_import_command)
        self.assertEqual(mg.COMMITTING_STATE, "committing")
        self.assertIn(mg.COMMITTING_STATE, mg.TARGET_CLOSED_STATES)
