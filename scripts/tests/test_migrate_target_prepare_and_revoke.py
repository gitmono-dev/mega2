"""DL-75: `prepare-target --source-grant-key-sha256`, the durable `PENDING` commit,
the paired `revoke_commit`, the PENDING/REVOKED write block and the closed CLIs."""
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
from deploy_local.py import backup_restore as br
from deploy_local.py import manifest as mf
from deploy_local.py import migrator as mg
from deploy_local.py import updater as upd

FINGERPRINT = "ab" * 32
OTHER_FINGERPRINT = "cd" * 32
TARGET_ID = "target-0001"
ORDINARY_OPS = ("deploy", "start", "rebuild", "backup", "restore", "update")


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


class AnchorDocker(AnchoredAuthorityDocker):
    """Deterministic dual-anchor observation used by every positive prepare.

    Records every Docker call; ``broken`` answers no authority object at all.
    """

    def __init__(self, authority_root, *, broken=False):
        super().__init__(authority_root, "dep-tgt")
        self.root = str(authority_root)
        self.broken = broken
        self.calls = []

    def run(self, *argv):
        argv = tuple(str(item) for item in argv)
        self.calls.append(argv)
        if self.broken:
            return 1, "", "No such object"
        return super().run(*argv)


def target_workspace(testcase, root, **overrides):
    authority = Path(root) / "secrets" / "mega2"
    authority.mkdir(mode=0o700, parents=True, exist_ok=True)
    document = {"manifest_version": mf.MANIFEST_VERSION, "project": "mega2", "deployment_id": "dep-tgt",
                "generation": 2, "authority_root": str(authority), "challenge_state": "clean"}
    document.update(overrides)
    path = authority / mf.MANIFEST_NAME
    path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)
    provision_write_authority(testcase, authority, document["deployment_id"])
    return {"manifest_path": str(path), "authority_root": str(authority), "target_id": TARGET_ID,
            "docker": AnchorDocker(authority)}


def root_state(root):
    state = {}
    for path in sorted(Path(root).rglob("*")):
        if path.is_file():
            state[str(path.relative_to(root))] = path.read_bytes()
    return state


def lock_files(authority_root):
    return sorted(name for name in os.listdir(authority_root) if name.endswith(".lock"))


def locks_are_held(authority_root, manifest_path):
    """True when this process already holds the prepare dual locks."""
    try:
        handles = mg.acquire_dual_locks(authority_root, manifest_path)
    except mg.MigrateError as exc:
        return exc.code == "TARGET_LOCKS_BUSY"
    mg.release_dual_locks(handles)
    return False


class D75PrepareTargetTests(unittest.TestCase):
    """DL-75: fingerprint anchor, the `PENDING` commit, `revoke_secret` and the closed CLIs."""

    def test_dl75_prepare_target_refuses_an_empty_or_foreign_fingerprint(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = target_workspace(self, tmp)
            before = Path(workspace["manifest_path"]).read_bytes()
            root_before = root_state(workspace["authority_root"])
            with self.assertRaises(mg.MigrateError) as caught:
                mg.prepare_target({}, drivers=workspace)
            self.assertEqual(caught.exception.code, "SOURCE_GRANT_KEY_REQUIRED")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.prepare_target({"source_grant_key_sha256": "ABC"}, drivers=workspace)
            self.assertEqual(caught.exception.code, "SOURCE_GRANT_KEY_INVALID")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.prepare_target({"source_grant_key_sha256": FINGERPRINT + "\n"}, drivers=workspace)
            self.assertEqual(caught.exception.code, "SOURCE_GRANT_KEY_INVALID")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.prepare_target({"source_grant_key_sha256": FINGERPRINT},
                                  drivers=dict(workspace, observed_grant_key_sha256=OTHER_FINGERPRINT))
            self.assertEqual(caught.exception.code, "SOURCE_GRANT_KEY_MISMATCH")
            self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), before)
            self.assertEqual(root_state(workspace["authority_root"]), root_before)
            self.assertEqual(workspace["docker"].calls, [])
            self.assertFalse((Path(workspace["authority_root"]) / "revoke-secret.json").exists())

    def test_dl75_manifest_pin_mismatch_is_refused_before_any_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = target_workspace(self, tmp, source_grant_key_sha256=OTHER_FINGERPRINT)
            before = Path(workspace["manifest_path"]).read_bytes()
            with self.assertRaises(mg.MigrateError) as caught:
                mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=workspace)
            self.assertEqual(caught.exception.code, "SOURCE_GRANT_KEY_MISMATCH")
            self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), before)
            self.assertEqual(lock_files(workspace["authority_root"]), [])
            self.assertFalse((Path(workspace["authority_root"]) / "revoke-secret.json").exists())

    def test_dl75_prepare_target_commits_pending_with_the_pinned_fingerprint(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = target_workspace(self, tmp)
            reads = []
            original_load = mg.mf.load_manifest

            def recording_load(path):
                reads.append(locks_are_held(workspace["authority_root"], workspace["manifest_path"]))
                return original_load(path)

            with mock.patch.object(mg.mf, "load_manifest", recording_load):
                result = mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=workspace)
            self.assertEqual(result["challenge_state"], "PENDING")
            document = mf.load_manifest(Path(workspace["manifest_path"]))
            self.assertEqual(document["challenge_state"], "PENDING")
            self.assertEqual(document["source_grant_key_sha256"], FINGERPRINT)
            self.assertEqual(document["target_prepare"]["source_grant_key_sha256"], FINGERPRINT)
            self.assertEqual(document["target_prepare"]["challenge"], result["challenge"])
            self.assertEqual(document["target_prepare"]["target_id"], TARGET_ID)
            self.assertEqual(document["generation"], 2)
            self.assertEqual(len(result["challenge"]), 64)
            self.assertIn(True, reads)
            self.assertGreaterEqual(len(workspace["docker"].calls), 2)
            with self.assertRaises(mg.MigrateError) as caught:
                mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=workspace)
            self.assertEqual(caught.exception.code, "AUTHORITY_STATE_BLOCKED")

    def test_dl75_prepare_target_writes_a_0600_revoke_secret_under_the_dual_locks(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = target_workspace(self, tmp)
            synced = []
            replaces = []
            original_write = mg.write_revoke_secret
            original_sync = mg.mf.sync_manifest_durable
            held_at_commit = []

            def recording_write(authority_root, **kwargs):
                def replace(source, destination):
                    replaces.append((str(source), str(destination)))
                    return os.replace(source, destination)

                kwargs["replace"] = replace
                return original_write(authority_root, **kwargs)

            def recording_sync(*args, **kwargs):
                held_at_commit.append(locks_are_held(workspace["authority_root"], workspace["manifest_path"]))
                return original_sync(*args, **kwargs)

            with mock.patch.object(mg, "write_revoke_secret", recording_write), \
                    mock.patch.object(mg.mf, "sync_manifest_durable", recording_sync):
                result = mg.prepare_target({"source_grant_key_sha256": FINGERPRINT},
                                           drivers=dict(workspace, dir_sync=lambda d: synced.append(Path(d))))
            secret_path = Path(result["revoke_secret_path"])
            self.assertEqual(secret_path.name, "revoke-secret.json")
            self.assertEqual(os.stat(secret_path).st_mode & 0o777, 0o600)
            self.assertIn(Path(workspace["authority_root"]), synced)
            self.assertEqual(held_at_commit, [True])
            self.assertEqual(len(replaces), 1)
            self.assertTrue(replaces[0][0].startswith(str(Path(workspace["authority_root"]) / ".revoke-secret.")))
            self.assertTrue(replaces[0][1].endswith("revoke-secret.json"))
            payload = json.loads(secret_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["challenge"], result["challenge"])
            self.assertEqual(payload["target_id"], TARGET_ID)
            self.assertEqual(len(payload["revoke_secret"]), 64)
            self.assertEqual(sorted(p.name for p in Path(workspace["authority_root"]).glob(".revoke-secret.*")), [])
            self.assertEqual(lock_files(workspace["authority_root"]),
                             ["authority.lock", "deployment-manifest.lock"])
            for name in lock_files(workspace["authority_root"]):
                mode = os.stat(Path(workspace["authority_root"]) / name).st_mode & 0o777
                self.assertEqual(mode, 0o600, name)

    def test_dl75_prepare_target_returns_the_paired_revoke_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = target_workspace(self, tmp)
            result = mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=workspace)
            secret = json.loads(Path(result["revoke_secret_path"]).read_text(encoding="utf-8"))["revoke_secret"]
            expected = mg.revoke_commit_for(secret, target_id=TARGET_ID, target_challenge=result["challenge"])
            self.assertEqual(result["revoke_commit"], expected)
            self.assertEqual(len(result["revoke_commit"]), 64)
            self.assertNotIn("revoke_secret", result)
            self.assertNotEqual(result["revoke_commit"],
                                mg.revoke_commit_for(secret, target_id=TARGET_ID, target_challenge="other"))
            self.assertNotEqual(result["revoke_commit"],
                                mg.revoke_commit_for("00" * 32, target_id=TARGET_ID,
                                                     target_challenge=result["challenge"]))
            document = mf.load_manifest(Path(workspace["manifest_path"]))
            self.assertEqual(document["target_prepare"]["challenge"], result["challenge"])

    def test_dl75_pending_refuses_every_ordinary_write_without_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = target_workspace(self, tmp)
            mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=workspace)
            manifest = Path(workspace["manifest_path"])
            before = manifest.read_bytes()
            root_before = root_state(workspace["authority_root"])
            unblocked = 0
            for op in ORDINARY_OPS:
                info = mf.inspect_local_write_authority(manifest, op, read_only=True,
                                                        authority_root=workspace["authority_root"],
                                                        docker=workspace["docker"])
                if info["allowed"]:
                    unblocked += 1
                self.assertEqual(info["error"]["code"], "AUTHORITY_STATE_BLOCKED", op)
            self.assertEqual(unblocked, 0)
            with mock.patch.object(mf, "foreign_active_grant", lambda project, root: None, create=True):
                for gate, op in ((br.preflight_gate, "backup"), (br.restore_preflight_gate, "restore")):
                    with self.assertRaises(br.BackupError) as caught:
                        gate(str(manifest), authority_root=workspace["authority_root"],
                             docker=workspace["docker"])
                    self.assertEqual(caught.exception.code, "AUTHORITY_STATE_BLOCKED", op)
                for op in ORDINARY_OPS:
                    with self.assertRaises(br.BackupError) as caught:
                        br.write_authority_gate(str(manifest), op, authority_root=workspace["authority_root"],
                                                docker=workspace["docker"])
                    self.assertEqual(caught.exception.code, "AUTHORITY_STATE_BLOCKED", op)
            with self.assertRaises(upd.UpdateError) as caught:
                upd.precheck_foundations({"project": "mega2"}, workspace["authority_root"],
                                         workspace["docker"], None, argv=[], dry_run=True)
            self.assertEqual(caught.exception.code, "AUTHORITY_STATE_BLOCKED")
            self.assertEqual(manifest.read_bytes(), before)
            self.assertEqual(root_state(workspace["authority_root"]), root_before)

    def test_dl75_revoked_reports_target_revoked_only_on_the_internal_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = target_workspace(self, tmp, challenge_state="REVOKED")
            manifest = Path(workspace["manifest_path"])
            for op in ORDINARY_OPS:
                info = mf.inspect_local_write_authority(manifest, op, read_only=True,
                                                        authority_root=workspace["authority_root"],
                                                        docker=workspace["docker"])
                self.assertEqual(info["error"]["code"], "AUTHORITY_STATE_BLOCKED", op)
            info = mf.inspect_local_write_authority(manifest, "migrate_import_cutover", read_only=True,
                                                    authority_root=workspace["authority_root"],
                                                    docker=workspace["docker"])
            self.assertEqual(info["error"]["code"], "TARGET_REVOKED")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=workspace)
            self.assertEqual(caught.exception.code, "TARGET_REVOKED")
            self.assertFalse((Path(workspace["authority_root"]) / "revoke-secret.json").exists())

    def test_dl75_target_clis_are_open_post_127(self):
        self.assertTrue(mg.MIGRATE_TARGET_CLI_OPEN)
        self.assertTrue(mg.MIGRATE_REVOKE_CUTOVER_CLI_OPEN)
        self.assertTrue(mg.MIGRATE_CUTOVER_CLI_OPEN)
        with tempfile.TemporaryDirectory() as tmp:
            private = Path(tmp)
            env = {
                "HOME": str(private / "home"),
                "MEGA2_DEPLOY_DIR": str(private / "deploy"),
                "XDG_CONFIG_HOME": str(private / "xdg"),
            }
            with mock.patch.dict(os.environ, env):
                # No live target manifest: the opened entry is a zero-write preflight.
                out, err = io.StringIO(), io.StringIO()
                argv = ["prepare-target", "--source-grant-key-sha256", FINGERPRINT]
                self.assertEqual(mg.migrate_cli(argv, out=out, err=err), 0, err.getvalue())
                self.assertEqual(json.loads(out.getvalue()), {
                    "ok": True,
                    "preflight": "PREPARE_TARGET_PREFLIGHT",
                    "source_grant_key_sha256": FINGERPRINT,
                    "wrote": False,
                })
                self.assertEqual(err.getvalue(), "")
                expectation = (
                    (["revoke-cutover"], "REVOKE_TARGET_REQUIRED", "MIGRATE_REVOKE_CUTOVER_NOT_YET_ENABLED"),
                    (["cutover"], "MIGRATE_ENTRY_UNWIRED", "MIGRATE_ENTRY_UNWIRED"),
                )
                for argv, code, closed in expectation:
                    out, err = io.StringIO(), io.StringIO()
                    self.assertEqual(mg.migrate_cli(argv, out=out, err=err), 2, code)
                    self.assertEqual(json.loads(err.getvalue())["error"]["code"], code)
                    self.assertEqual(out.getvalue(), "")
                closed_cases = (
                    (["prepare-target", "--source-grant-key-sha256", FINGERPRINT], "MIGRATE_TARGET_CLI_OPEN",
                     "MIGRATE_TARGET_NOT_YET_ENABLED"),
                    (["revoke-cutover"], "MIGRATE_REVOKE_CUTOVER_CLI_OPEN", "MIGRATE_REVOKE_CUTOVER_NOT_YET_ENABLED"),
                )
                for argv, flag, closed in closed_cases:
                    with mock.patch.object(mg, flag, False):
                        out, err = io.StringIO(), io.StringIO()
                        self.assertEqual(mg.migrate_cli(argv, out=out, err=err), 2, closed)
                    self.assertEqual(json.loads(err.getvalue())["error"]["code"], closed)
                    self.assertEqual(out.getvalue(), "")
            self.assertEqual(sorted(path.name for path in private.iterdir()), [])
        parsed = mg.parse_migrate_args(["prepare-target", "--source-grant-key-sha256=" + FINGERPRINT])
        self.assertEqual(parsed["source_grant_key_sha256"], FINGERPRINT)

    def test_dl75_interrupted_sync_retry_returns_the_same_commitment(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = target_workspace(self, tmp)
            calls = []

            def dir_sync(directory):
                calls.append(Path(directory))
                if len(calls) == 2:
                    raise OSError(5, "input/output error")

            # Settled manifest contract: a parent sync failing after os.replace is
            # MANIFEST_DIR_SYNC_PENDING and leaves the pending marker for reconciliation.
            with self.assertRaises(mf.AuthorityError) as caught:
                mg.prepare_target({"source_grant_key_sha256": FINGERPRINT},
                                  drivers=dict(workspace, dir_sync=dir_sync))
            self.assertEqual(caught.exception.code, "MANIFEST_DIR_SYNC_PENDING")
            manifest = Path(workspace["manifest_path"])
            self.assertTrue(mf.pending_sync(manifest))
            document = mf.load_manifest(manifest)
            self.assertEqual(document["challenge_state"], "PENDING")
            secret_path = Path(workspace["authority_root"]) / "revoke-secret.json"
            self.assertTrue(secret_path.is_file())
            secret = json.loads(secret_path.read_text(encoding="utf-8"))["revoke_secret"]
            expected = mg.revoke_commit_for(secret, target_id=TARGET_ID,
                                            target_challenge=document["target_prepare"]["challenge"])
            before = manifest.read_bytes()
            recovered = mg.prepare_target({"source_grant_key_sha256": FINGERPRINT},
                                          drivers=dict(workspace, dir_sync=lambda d: None))
            self.assertTrue(recovered["recovered"])
            self.assertEqual(recovered["revoke_commit"], expected)
            self.assertEqual(recovered["challenge"], document["target_prepare"]["challenge"])
            self.assertEqual(manifest.read_bytes(), before)
            self.assertEqual(json.loads(secret_path.read_text(encoding="utf-8"))["revoke_secret"], secret)

    def test_dl75_interrupted_prepare_without_its_secret_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = target_workspace(self, tmp)
            calls = []

            def dir_sync(directory):
                calls.append(Path(directory))
                if len(calls) == 2:
                    raise OSError(5, "input/output error")

            with self.assertRaises(mf.AuthorityError) as interrupted:
                mg.prepare_target({"source_grant_key_sha256": FINGERPRINT},
                                  drivers=dict(workspace, dir_sync=dir_sync))
            self.assertEqual(interrupted.exception.code, "MANIFEST_DIR_SYNC_PENDING")
            manifest = Path(workspace["manifest_path"])
            self.assertTrue(mf.pending_sync(manifest))
            secret_path = Path(workspace["authority_root"]) / "revoke-secret.json"
            secret_path.unlink()
            before = manifest.read_bytes()
            with self.assertRaises(mg.MigrateError) as caught:
                mg.prepare_target({"source_grant_key_sha256": FINGERPRINT},
                                  drivers=dict(workspace, dir_sync=lambda d: None))
            self.assertEqual(caught.exception.code, "REVOKE_SECRET_REQUIRED")
            self.assertEqual(manifest.read_bytes(), before)
            self.assertFalse(secret_path.exists())

    def test_dl75_failed_pending_commit_unlinks_the_new_secret(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = target_workspace(self, tmp)
            before = Path(workspace["manifest_path"]).read_bytes()

            def boom(*args, **kwargs):
                raise mg.MigrateError("MANIFEST_DIR_SYNC_PENDING", "parent directory sync failed")

            original = mg.commit_target_prepared
            mg.commit_target_prepared = boom
            try:
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=workspace)
                self.assertEqual(caught.exception.code, "MANIFEST_DIR_SYNC_PENDING")
            finally:
                mg.commit_target_prepared = original
            self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), before)
            self.assertFalse((Path(workspace["authority_root"]) / "revoke-secret.json").exists())
            handles = mg.acquire_dual_locks(workspace["authority_root"], workspace["manifest_path"])
            mg.release_dual_locks(handles)

    def test_dl75_unexpected_existing_secret_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = target_workspace(self, tmp)
            secret_path = Path(workspace["authority_root"]) / "revoke-secret.json"
            secret_path.write_text(json.dumps({"schema": "mega2.revoke-secret.v1", "target_id": TARGET_ID,
                                               "challenge": "old", "revoke_secret": "11" * 32}) + "\n",
                                   encoding="utf-8")
            os.chmod(secret_path, 0o600)
            before = secret_path.read_bytes()
            manifest_before = Path(workspace["manifest_path"]).read_bytes()
            with self.assertRaises(mg.MigrateError) as caught:
                mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=workspace)
            self.assertEqual(caught.exception.code, "REVOKE_SECRET_EXISTS")
            self.assertEqual(secret_path.read_bytes(), before)
            self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), manifest_before)
            self.assertEqual(lock_files(workspace["authority_root"]), [])

    def test_dl75_independent_manifest_copy_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = target_workspace(self, tmp)
            live = Path(workspace["manifest_path"])
            copy_path = live.with_name("copy.json")
            copy_path.write_bytes(live.read_bytes())
            drivers = dict(workspace, manifest_path=str(copy_path))
            with self.assertRaises(mg.MigrateError) as caught:
                mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=drivers)
            self.assertEqual(caught.exception.code, "TARGET_MANIFEST_NOT_CANONICAL")
            self.assertEqual(mf.load_manifest(live)["challenge_state"], "clean")
            self.assertEqual(mf.load_manifest(copy_path)["challenge_state"], "clean")
            self.assertEqual(lock_files(workspace["authority_root"]), [])
            self.assertFalse((Path(workspace["authority_root"]) / "revoke-secret.json").exists())

    def test_dl75_busy_dual_lock_refuses_before_pending(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = target_workspace(self, tmp)
            handles = mg.acquire_dual_locks(workspace["authority_root"], workspace["manifest_path"])
            try:
                before = Path(workspace["manifest_path"]).read_bytes()
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=workspace)
                self.assertEqual(caught.exception.code, "TARGET_LOCKS_BUSY")
                self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), before)
                self.assertFalse((Path(workspace["authority_root"]) / "revoke-secret.json").exists())
            finally:
                mg.release_dual_locks(handles)

    def test_dl75_dual_authority_is_required_before_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = target_workspace(self, tmp)
            before = Path(workspace["manifest_path"]).read_bytes()
            with self.assertRaises(mg.MigrateError) as caught:
                mg.prepare_target({"source_grant_key_sha256": FINGERPRINT},
                                  drivers=dict(workspace, docker=None))
            self.assertEqual(caught.exception.code, "TARGET_AUTHORITY_REQUIRED")
            self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), before)
            self.assertEqual(lock_files(workspace["authority_root"]), [])
            broken = dict(workspace, docker=AnchorDocker(workspace["authority_root"], broken=True))
            with self.assertRaises(mg.MigrateError) as caught:
                mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=broken)
            self.assertEqual(caught.exception.code, "AUTHORITY_CONFLICT")
            self.assertEqual(Path(workspace["manifest_path"]).read_bytes(), before)
            self.assertEqual(lock_files(workspace["authority_root"]), [])
            self.assertFalse((Path(workspace["authority_root"]) / "revoke-secret.json").exists())

    def test_dl75_reconciliation_never_runs_before_the_anchor_proof(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = target_workspace(self, tmp)
            manifest = Path(workspace["manifest_path"])
            marker = mf.postdeploy_sync_marker(manifest)
            marker.write_text("pending\n", encoding="utf-8")
            root_before = root_state(workspace["authority_root"])
            broken = dict(workspace, docker=AnchorDocker(workspace["authority_root"], broken=True))
            with self.assertRaises(mg.MigrateError) as caught:
                mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=broken)
            self.assertEqual(caught.exception.code, "AUTHORITY_CONFLICT")
            self.assertTrue(marker.exists())
            self.assertEqual(root_state(workspace["authority_root"]), root_before)
            self.assertEqual(lock_files(workspace["authority_root"]), [])

    def test_dl75_eligibility_is_rechecked_after_reconciliation(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = target_workspace(self, tmp)
            manifest = Path(workspace["manifest_path"])
            marker = mf.postdeploy_sync_marker(manifest)
            marker.write_text("pending\n", encoding="utf-8")
            original = mg.mf.complete_pending_sync

            def reconcile_then_revoke(path, *, dir_sync=None):
                original(path, dir_sync=dir_sync)
                document = mf.load_manifest(path)
                document["challenge_state"] = "REVOKED"
                manifest.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
                os.chmod(manifest, 0o600)
                return True

            with mock.patch.object(mg.mf, "complete_pending_sync", reconcile_then_revoke):
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=workspace)
            self.assertEqual(caught.exception.code, "TARGET_REVOKED")
            self.assertFalse(marker.exists())
            self.assertFalse((Path(workspace["authority_root"]) / "revoke-secret.json").exists())

    def test_dl75_read_failure_under_the_locks_releases_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = target_workspace(self, tmp)
            original = mg.mf.load_manifest
            calls = []

            def flaky(path):
                calls.append(str(path))
                if len(calls) == 3:
                    raise OSError(5, "input/output error")
                return original(path)

            with mock.patch.object(mg.mf, "load_manifest", flaky):
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.prepare_target({"source_grant_key_sha256": FINGERPRINT}, drivers=workspace)
            self.assertEqual(caught.exception.code, "TARGET_MANIFEST_UNREADABLE")
            self.assertEqual(len(calls), 3)
            handles = mg.acquire_dual_locks(workspace["authority_root"], workspace["manifest_path"])
            self.assertEqual(len(handles), 2)
            mg.release_dual_locks(handles)
            self.assertEqual(mf.load_manifest(Path(workspace["manifest_path"]))["challenge_state"], "clean")
