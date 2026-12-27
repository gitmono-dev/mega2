"""DL-34: `migrate import --intent=drill` authenticated unpack, `DRILL_ARCHIVE_REQUIRED`,
`DEP-DL-07` rebind refusal and the isolated `verify-clone`."""
import io
import json
import os
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import manifest as mf
from deploy_local.py import migrator as mg

PASSPHRASE = b"drill-passphrase"
KDF_ITERS = 600000
MASTER_SALT = b"m" * 16
ENC_SALT = b"e" * 8


def tar_bytes(files, *, raw_members=()):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, data in sorted(files.items()):
            payload = data.encode("utf-8")
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            info.mode = 0o600
            archive.addfile(info, io.BytesIO(payload))
        for name, kind in raw_members:
            info = tarfile.TarInfo(name)
            info.type = kind
            if kind == tarfile.SYMTYPE:
                info.linkname = "/etc/passwd"
            archive.addfile(info)
    return buffer.getvalue()


def seal_drill(plaintext, *, kind="drill", generation=0, tamper=None, header_fields=None):
    fields = {"bundle_kind": kind, "source_generation": generation, "project": "mega2"}
    if header_fields:
        fields.update(header_fields)
    envelope = mg.seal_bundle(
        plaintext=plaintext, passphrase=PASSPHRASE, master_salt=MASTER_SALT, enc_salt=ENC_SALT,
        header_fields=fields,
            )
    if tamper == "mac":
        envelope["header"]["mac_hex"] = "0" * 64
    if tamper == "payload_mac":
        envelope["header"]["payload_mac"] = "0" * 64
    return envelope


def write_manifest(root, **overrides):
    document = {"manifest_version": 1, "project": "mega2", "generation": 3, "challenge_state": "clean",
                "deployment_id": "dep-0001"}
    document.update(overrides)
    path = Path(root) / mf.MANIFEST_NAME
    path.write_text(json.dumps(document), encoding="utf-8")
    os.chmod(path, 0o600)
    return path


class D34DrillUnpackTests(unittest.TestCase):
    """DL-34: authenticated unpack, archive gate, rebind gate and the isolated clone."""

    def unpack(self, root, plaintext, **kwargs):
        archive = Path(root) / "drill.tar"
        mg.write_bundle_archive(archive, seal_drill(plaintext, **kwargs))
        return mg.open_drill_archive(archive, passphrase=PASSPHRASE, work_root=root, run_id="run-1",
                                     )

    def test_dl34_hmac_mismatch_wipes_the_workspace_and_refuses_the_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plaintext = tar_bytes({"payload/data.txt": "drill-payload"})
            with self.assertRaises(mg.MigrateError) as caught:
                self.unpack(root, plaintext, tamper="mac")
            self.assertEqual(caught.exception.code, "BUNDLE_MAC_MISMATCH")
            self.assertEqual(list(root.glob("mega2-drill-workspace-*")), [])

    def test_dl34_tar_validation_mismatch_wipes_the_workspace_and_refuses_the_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plaintext = tar_bytes({"payload/ok.txt": "ok"}, raw_members=[("../escape.txt", tarfile.REGTYPE)])
            with self.assertRaises(mg.MigrateError) as caught:
                self.unpack(root, plaintext)
            self.assertEqual(caught.exception.code, "ARCHIVE_TAR_UNSAFE")
            self.assertEqual(list(root.glob("mega2-drill-workspace-*")), [])

    def test_dl34_payload_mac_mismatch_refuses_the_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plaintext = tar_bytes({"payload/data.txt": "drill-payload"})
            with self.assertRaises(mg.MigrateError) as caught:
                self.unpack(root, plaintext, tamper="payload_mac")
            self.assertEqual(caught.exception.code, "BUNDLE_SNAPSHOT_MISMATCH")
            self.assertEqual(list(root.glob("mega2-drill-workspace-*")), [])

    def test_dl34_archive_without_drill_bundle_kind_reports_drill_archive_required(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plaintext = tar_bytes({"payload/data.txt": "cutover-payload"})
            with self.assertRaises(mg.MigrateError) as caught:
                self.unpack(root, plaintext, kind="cutover")
            self.assertEqual(caught.exception.code, "DRILL_ARCHIVE_REQUIRED")
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "absent.tar"
            with self.assertRaises(mg.MigrateError) as caught:
                mg.open_drill_archive(missing, passphrase=PASSPHRASE, work_root=tmp, run_id="run-2",
                                      )
            self.assertEqual(caught.exception.code, "DRILL_ARCHIVE_REQUIRED")

    def test_dl34_drill_import_refuses_a_frozen_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            frozen = write_manifest(root, challenge_state="cutover-frozen")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.migrate_import_drill_authority(frozen)
            self.assertEqual(caught.exception.code, "AUTHORITY_STATE_BLOCKED")
            clean = write_manifest(root, challenge_state="clean")
            info = mg.migrate_import_drill_authority(clean)
            self.assertTrue(info["allowed"])
            self.assertEqual(info["op"], "migrate_import_drill")

    def test_dl34_physical_identity_archive_needs_dep_dl_07_support(self):
        class FakePg:
            def query(self, sql, params=()):
                return [(1, "pending", None, 0, None, 0, None, None, None, "{}")]

        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "drill.tar"
            plaintext = tar_bytes({
                "payload/var/lib/mega2/pg-physical-identity.json": "{}",
                "payload/var/lib/mega2/data.txt": "x",
            })
            mg.write_bundle_archive(archive, seal_drill(plaintext, generation=3))
            options = {"archive": str(archive)}
            drivers = {"passphrase": PASSPHRASE, "work_root": tmp, "run_id": "run-3", "kdf_iters": KDF_ITERS,
                       "expected_generation": 3}
            with self.assertRaises(mg.MigrateError) as caught:
                mg.run_drill_import(options, drivers=drivers)
            self.assertEqual(caught.exception.code, "MEGA2_IDENTITY_REBIND_UNSUPPORTED")
            self.assertEqual(list(Path(tmp).glob("mega2-drill-workspace-*")), [])
            result = mg.run_drill_import(options, drivers=dict(
                drivers, identity_rebind_support=True, pg=FakePg(),
            ))
            self.assertTrue(result["ok"])
            self.assertIn("payload/var/lib/mega2/pg-physical-identity.json", result["members"])
            self.assertEqual(os.stat(result["workspace"]).st_mode & 0o777, 0o700)
            self.assertTrue((Path(result["restore_root"]) / "provenance" / "pg-physical-identity.json").is_file())
            self.assertFalse((Path(result["restore"]["payload_root"]) / "pg-physical-identity.json").exists())

    def test_dl34_pinned_pull_never_rebind_is_refused(self):
        members = ["payload/pg-physical-identity.json"]
        with self.assertRaises(mg.MigrateError) as caught:
            mg.assert_target_rebind_refused(members=members, target_server_address="10.0.0.9", image="mega2:pinned")
        self.assertEqual(caught.exception.code, "DRILL_TARGET_REBIND_REFUSED")
        with self.assertRaises(mg.MigrateError) as caught:
            mg.assert_target_rebind_refused(members=members, target_server_address="10.0.0.9",
                                            image="mega2:pinned", pull="always")
        self.assertEqual(caught.exception.code, "DRILL_PULL_POLICY_REQUIRED")
        self.assertIsNone(mg.assert_target_rebind_refused(members=["payload/data.txt"],
                                                          target_server_address="10.0.0.9", image="mega2:pinned"))

    def test_dl34_verify_clone_holds_internal_isolation(self):
        compose = mg.verify_clone_compose("mega2", image="mega2:verify-clone")
        self.assertTrue(mg.verify_clone_is_isolated(compose))
        self.assertTrue(compose["networks"]["verify-clone-internal"]["internal"])
        service = compose["services"]["mega2-verify-clone"]
        self.assertEqual(service["environment"]["MEGA2_OUTBOX_DISABLED"], "1")
        exposed = json.loads(json.dumps(compose))
        exposed["services"]["mega2-verify-clone"]["ports"] = ["8080:8080"]
        self.assertFalse(mg.verify_clone_is_isolated(exposed))

    def test_dl34_drill_import_cli_stays_closed(self):
        out, err = io.StringIO(), io.StringIO()
        code = mg.migrate_cli(["import", "--intent=drill", "/nonexistent"], out=out, err=err)
        self.assertEqual(code, 2)
        observed = json.loads(err.getvalue())["error"]["code"]
        if mg.MIGRATE_DRILL_CLI_OPEN:
            self.assertEqual(observed, "DRILL_ARCHIVE_REQUIRED")
        else:
            self.assertEqual(observed, "MIGRATE_DRILL_NOT_YET_ENABLED")
        self.assertTrue(mg.migrate_gate_state()["migrate unfreeze"])
        self.assertFalse(mg.migrate_gate_state()["migrate export"])
        with mock.patch.object(mg, "MIGRATE_UNFREEZE_CLI_OPEN", False):
            err = io.StringIO()
            code = mg.migrate_cli(["unfreeze"], out=out, err=err)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_UNFREEZE_NOT_YET_ENABLED")

    def test_dl34_pathless_drill_import_reports_drill_archive_required(self):
        out, err = io.StringIO(), io.StringIO()
        code = mg.migrate_cli(["import", "--intent=drill"], out=out, err=err)
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "DRILL_ARCHIVE_REQUIRED")
        err = io.StringIO()
        code = mg.migrate_cli(["import", "--intent=cutover"], out=out, err=err)
        self.assertEqual(code, 2)
        observed = json.loads(err.getvalue())["error"]["code"]
        if mg.MIGRATE_CUTOVER_CLI_OPEN:
            self.assertEqual(observed, "CUTOVER_BUNDLE_REQUIRED")
        else:
            self.assertEqual(observed, "MIGRATE_CUTOVER_NOT_YET_ENABLED")

    def test_dl34_payload_mac_recomputed_header_still_refuses_after_decrypt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plaintext = tar_bytes({"payload/data.txt": "drill-payload"})
            envelope = seal_drill(plaintext)
            envelope["header"]["payload_mac"] = "0" * 64
            header = envelope["header"]
            canonical = mg.canonical_header_bytes(header)
            master_salt = bytes.fromhex(header["master_salt_hex"])
            enc_salt = bytes.fromhex(header["enc_salt_hex"])
            raw = envelope["raw_ciphertext"]
            snapshot = mg.final_snapshot_sha256(canonical, master_salt, enc_salt, raw)
            header["final_snapshot_sha256"] = snapshot
            _k_enc, k_mac = mg.derive_master_keys(PASSPHRASE, master_salt)
            header["mac_hex"] = mg.outer_mac_hex(k_mac, canonical, master_salt, enc_salt, raw, snapshot)
            archive = root / "drill.tar"
            mg.write_bundle_archive(archive, envelope)
            with self.assertRaises(mg.MigrateError) as caught:
                mg.open_drill_archive(archive, passphrase=PASSPHRASE, work_root=root, run_id="run-mac")
            self.assertEqual(caught.exception.code, "BUNDLE_PAYLOAD_MAC_MISMATCH")
            self.assertEqual(list(root.glob("mega2-drill-workspace-*")), [])

    def test_dl34_frozen_manifest_blocks_run_drill_import(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            frozen = write_manifest(root, challenge_state="cutover-frozen")
            archive = root / "drill.tar"
            mg.write_bundle_archive(archive, seal_drill(tar_bytes({"payload/data.txt": "x"})))
            with self.assertRaises(mg.MigrateError) as caught:
                mg.run_drill_import(
                    {"archive": str(archive)},
                    drivers={"passphrase": PASSPHRASE, "work_root": tmp, "run_id": "run-fence",
                             "manifest_path": str(frozen)},
                )
            self.assertEqual(caught.exception.code, "AUTHORITY_STATE_BLOCKED")
            self.assertEqual(list(root.glob("mega2-drill-workspace-*")), [])

    def test_dl34_workspace_wipe_surfaces_permission_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            space = Path(tmp) / "mega2-drill-workspace-run-wipe"
            space.mkdir(mode=0o700)
            (space / "payload.txt").write_text("secret", encoding="utf-8")
            with mock.patch.object(mg.shutil, "rmtree", side_effect=PermissionError("denied")):
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.wipe_drill_workspace(space)
            self.assertEqual(caught.exception.code, "DRILL_WORKSPACE_WIPE_FAILED")
            self.assertTrue(space.exists())

    def test_dl34_workspace_collision_is_not_deleted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = mg.drill_workspace(root, run_id="same")
            marker = first / "marker"
            marker.write_text("keep", encoding="utf-8")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.drill_workspace(root, run_id="same")
            self.assertEqual(caught.exception.code, "DRILL_WORKSPACE_COLLISION")
            self.assertEqual(marker.read_text(encoding="utf-8"), "keep")
            with self.assertRaises(mg.MigrateError):
                mg.drill_workspace(root, run_id="../escape")

    def test_dl34_extraction_error_wipes_partial_plaintext(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "drill.tar"
            mg.write_bundle_archive(archive, seal_drill(tar_bytes({"a": "first", "a/b": "second"})))
            with self.assertRaises(mg.MigrateError):
                mg.open_drill_archive(archive, passphrase=PASSPHRASE, work_root=root, run_id="run-1")
            self.assertEqual(list(root.glob("mega2-drill-workspace-*")), [])

    def test_dl34_xdg_manifest_is_fenced(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            frozen = root / "mega2" / "secrets" / "mega2"
            frozen.mkdir(parents=True)
            path = write_manifest(frozen, challenge_state="cutover-frozen")
            archive = root / "drill.tar"
            mg.write_bundle_archive(archive, seal_drill(tar_bytes({"payload/data.txt": "x"})))
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(root), "MEGA2_DEPLOY_DIR": "", "HOME": str(root / "empty")}, clear=False):
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.run_drill_import({"archive": str(archive)}, drivers={"passphrase": PASSPHRASE, "work_root": root, "run_id": "run-xdg"})
            self.assertEqual(caught.exception.code, "AUTHORITY_STATE_BLOCKED")
            self.assertTrue(path.exists())

    def test_dl34_pinned_rebind_driver_and_clone_guards(self):
        calls = []

        class Driver:
            def run(self, *argv):
                calls.append(tuple(str(item) for item in argv))
                return 1, "", "rebind refused"

        with self.assertRaises(mg.MigrateError):
            mg.assert_target_rebind_refused(
                members=["payload/pg-physical-identity.json"],
                target_server_address="10.0.0.9", image="mega2:pinned", docker=Driver(),
            )
        self.assertEqual(calls[0][:4], ("run", "--pull", "never", "--network"))
        self.assertEqual(calls[0][-1], "10.0.0.9")
        compose = mg.verify_clone_compose("mega2", image="mega2:verify-clone")
        missing_network = json.loads(json.dumps(compose))
        del missing_network["services"]["mega2-verify-clone"]["networks"]
        self.assertFalse(mg.verify_clone_is_isolated(missing_network))
        missing_outbox = json.loads(json.dumps(compose))
        del missing_outbox["services"]["mega2-verify-clone"]["environment"]["MEGA2_OUTBOX_DISABLED"]
        self.assertFalse(mg.verify_clone_is_isolated(missing_outbox))


class FakePg:
    def __init__(self, rows=None):
        self.rows = list(rows or [(1, "pending", None, 0, None, 0, None, None, None, "{}")])
        self.queries = []

    def query(self, sql, params=()):
        self.queries.append(sql)
        return list(self.rows)


class D149DrillRestoreAndOutboxTests(unittest.TestCase):
    """DL-149: provenance-only source anchor, writable payload, outbox silence, closed CLIs."""

    def workspace(self, root, files, modes=None, dir_modes=None):
        space = Path(root) / "mega2-drill-workspace-run-1"
        space.mkdir(mode=0o700, parents=True)
        for name, data in sorted(files.items()):
            path = space / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(data, encoding="utf-8")
            os.chmod(path, (modes or {}).get(name, 0o400))
        for name, mode in sorted((dir_modes or {}).items()):
            os.chmod(space / name, mode)
        return space

    def restore_payload(self, root):
        payload = Path(root) / "payload-root"
        payload.mkdir()
        (payload / "data.txt").write_text("payload", encoding="utf-8")
        return payload

    def test_dl149_restore_keeps_the_source_anchor_in_provenance_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            space = self.workspace(root, {
                "payload/var/lib/mega2/data/payload.txt": "payload",
                "payload/var/lib/mega2/.mega2-authority.json": "{\"deployment_id\": \"src\"}",
            })
            result = mg.restore_drill_workspace(space, target_root=root / "target")
            self.assertEqual(result["provenance"], [str(root / "target" / "provenance" / "source-authority-anchor.json")])
            self.assertTrue((root / "target" / "provenance" / "source-authority-anchor.json").is_file())
            restored = [Path(item) for item in result["restored"]]
            self.assertTrue(any(item.name == "payload.txt" for item in restored))
            self.assertFalse(any(item.name == mg.SOURCE_AUTHORITY_ANCHOR for item in restored))
            self.assertFalse((root / "target" / "var" / "lib" / "mega2" / ".mega2-authority.json").exists())

    def test_dl149_restore_makes_the_payload_posix_writable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            space = self.workspace(
                root,
                {"payload/var/lib/mega2/data/payload.txt": "payload"},
                dir_modes={"payload/var/lib/mega2": 0o700, "payload/var/lib/mega2/data": 0o555},
            )
            previous = os.umask(0o077)
            try:
                result = mg.restore_drill_workspace(space, target_root=root / "target")
            finally:
                os.umask(previous)
            payload_root = Path(result["payload_root"])
            self.assertEqual(payload_root, root / "target" / "var" / "lib" / "mega2")
            self.assertTrue(payload_root.is_dir())
            mode = os.stat(payload_root / "data" / "payload.txt").st_mode & 0o777
            self.assertEqual(mode, 0o600)
            self.assertTrue(os.access(payload_root / "data" / "payload.txt", os.W_OK))
            self.assertEqual(os.stat(payload_root).st_mode & 0o777, 0o700)
            self.assertEqual(os.stat(payload_root / "data").st_mode & 0o777, 0o755)
            self.assertGreaterEqual(result["modes"], 2)
            previous = os.umask(0o022)
            try:
                other = self.workspace(
                    root / "other",
                    {"payload/var/lib/mega2/data/payload.txt": "payload"},
                    dir_modes={"payload/var/lib/mega2": 0o750},
                )
                again = mg.restore_drill_workspace(other, target_root=root / "target-022")
            finally:
                os.umask(previous)
            self.assertEqual(os.stat(again["payload_root"]).st_mode & 0o777, 0o750)

    def test_dl149_isolated_verify_clone_outbox_worker_leaves_the_sentinel_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            payload = self.restore_payload(tmp)
            pg = FakePg([(1, "pending", None, 0, None, 0), (2, "pending", None, 0, None, 0)])
            result = mg.run_verify_clone_outbox({"pg": pg, "payload_root": str(payload)})
            self.assertEqual(result["worker"]["worker"], "outbox_worker")
            self.assertEqual(result["before"], result["after"])
            self.assertGreaterEqual(result["worker"]["cycles"], 1)
            self.assertEqual(pg.queries[0], mg.OUTBOX_SENTINEL_SQL)
            self.assertIn("state", pg.queries[0])
            self.assertIn("lease_expires_at", pg.queries[0])
            self.assertNotIn("locked_until", pg.queries[0])
            self.assertNotIn(" status", pg.queries[0])
            self.assertTrue(all("INSERT" not in sql and "UPDATE" not in sql for sql in pg.queries))
            volumes = result["compose"]["services"]["mega2-verify-clone"]["volumes"]
            self.assertEqual(volumes, ["%s:/var/lib/mega2:rw" % payload])
            self.assertTrue(result["compose"]["networks"]["verify-clone-internal"]["internal"])

            stopped = {"n": 0}

            class DrainWorker(mg.VerifyCloneOutboxWorker):
                def cycle(self):
                    pg.rows = [(1, "delivered", None, 1, None, 1)]
                    return super().cycle()

                def stop(self):
                    stopped["n"] += 1
                    return super().stop()

            with self.assertRaises(mg.MigrateError) as caught:
                mg.run_verify_clone_outbox({
                    "pg": pg, "payload_root": str(payload),
                    "start_outbox_worker": lambda compose: DrainWorker(
                        pg=pg, compose=compose, payload_root=payload,
                    ).start(),
                })
            self.assertEqual(caught.exception.code, "VERIFY_CLONE_OUTBOX_DRAINED")
            self.assertEqual(stopped["n"], 1)

            with self.assertRaises(mg.MigrateError) as caught:
                mg.run_verify_clone_outbox({
                    "pg": pg, "payload_root": str(payload),
                    "start_outbox_worker": lambda compose: {"worker": "noop"},
                })
            self.assertEqual(caught.exception.code, "VERIFY_CLONE_OUTBOX_WORKER_REQUIRED")

            zero = {"stopped": False}

            class ZeroCycle(mg.VerifyCloneOutboxWorker):
                def start(self):
                    self.assert_bound()
                    self.started = True
                    return self

                def cycle(self):
                    return 0

                def stop(self):
                    zero["stopped"] = True
                    return super().stop()

            with self.assertRaises(mg.MigrateError) as caught:
                mg.run_verify_clone_outbox({
                    "pg": pg, "payload_root": str(payload),
                    "start_outbox_worker": lambda compose: ZeroCycle(
                        pg=pg, compose=compose, payload_root=payload,
                    ).start(),
                })
            self.assertEqual(caught.exception.code, "VERIFY_CLONE_OUTBOX_CYCLE_UNPROVEN")
            self.assertTrue(zero["stopped"])

    def test_dl149_cutover_clis_stay_not_yet_enabled(self):
        expectations = (
            (["import", "--intent=drill", "/nonexistent"], "MIGRATE_DRILL_NOT_YET_ENABLED",
             mg.MIGRATE_DRILL_CLI_OPEN, "DRILL_ARCHIVE_REQUIRED"),
            (["import", "--intent=cutover", "/nonexistent"], "MIGRATE_CUTOVER_NOT_YET_ENABLED",
             mg.MIGRATE_CUTOVER_CLI_OPEN, "CUTOVER_BUNDLE_REQUIRED"),
            (["prepare-target"], "MIGRATE_TARGET_NOT_YET_ENABLED",
             mg.MIGRATE_TARGET_CLI_OPEN, "SOURCE_GRANT_KEY_REQUIRED"),
            (["revoke-cutover"], "MIGRATE_REVOKE_CUTOVER_NOT_YET_ENABLED",
             mg.MIGRATE_REVOKE_CUTOVER_CLI_OPEN, "REVOKE_TARGET_REQUIRED"),
            (["cutover"], "MIGRATE_CUTOVER_NOT_YET_ENABLED", mg.MIGRATE_CUTOVER_CLI_OPEN, None),
            (["authorize-cutover"], "MIGRATE_CUTOVER_NOT_YET_ENABLED",
             mg.MIGRATE_AUTHORIZE_CUTOVER_CLI_OPEN, "CUTOVER_GRANT_REQUIRED"),
        )
        for argv, closed, gate_open, opened in expectations:
            out, err = io.StringIO(), io.StringIO()
            self.assertEqual(mg.migrate_cli(argv, out=out, err=err), 2)
            observed = json.loads(err.getvalue())["error"]["code"]
            if gate_open:
                if opened is None:
                    self.assertNotEqual(observed, closed)
                else:
                    self.assertEqual(observed, opened)
            else:
                self.assertEqual(observed, closed)

    def test_dl149_cross_generation_archive_refuses_archive_generation_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "drill.tar"
            plaintext = tar_bytes({"payload/var/lib/mega2/data.txt": "payload"})
            mg.write_bundle_archive(archive, seal_drill(plaintext, generation=3))
            created = []
            original = Path.mkdir

            def spy(self, *args, **kwargs):
                created.append(str(self))
                return original(self, *args, **kwargs)

            with mock.patch.object(Path, "mkdir", spy):
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.open_drill_archive(archive, passphrase=PASSPHRASE, work_root=root, run_id="run-1",
                                          expected_generation=4)
            self.assertEqual(caught.exception.code, "ARCHIVE_GENERATION_MISMATCH")
            self.assertEqual(list(root.glob("mega2-drill-workspace-*")), [])
            self.assertFalse(any("mega2-drill-workspace-" in item for item in created))
            opened = mg.open_drill_archive(archive, passphrase=PASSPHRASE, work_root=root, run_id="run-2",
                                           expected_generation=3)
            self.assertEqual(opened["header"]["source_generation"], 3)
            self.assertIn("payload/var/lib/mega2/data.txt", opened["members"])

    def test_dl149_run_drill_import_restores_payload_and_proves_outbox_silence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "drill.tar"
            plaintext = tar_bytes({
                "payload/var/lib/mega2/data/payload.txt": "payload",
                "payload/var/lib/mega2/.mega2-authority.json": "{\"deployment_id\": \"src\"}",
            })
            mg.write_bundle_archive(archive, seal_drill(plaintext, generation=3))
            target = root / "restore"
            pg = FakePg()
            result = mg.run_drill_import(
                {"archive": str(archive)},
                drivers={
                    "passphrase": PASSPHRASE, "work_root": tmp, "run_id": "run-restore",
                    "expected_generation": 3, "target_root": str(target), "pg": pg,
                },
            )
            self.assertTrue(result["ok"])
            self.assertEqual(Path(result["restore"]["payload_root"]), target / "var" / "lib" / "mega2")
            self.assertTrue((target / "var" / "lib" / "mega2" / "data" / "payload.txt").is_file())
            self.assertFalse((target / "var" / "lib" / "mega2" / ".mega2-authority.json").exists())
            self.assertTrue((target / "provenance" / "source-authority-anchor.json").is_file())
            self.assertEqual(result["outbox"]["before"], result["outbox"]["after"])
            self.assertGreaterEqual(result["outbox"]["worker"]["cycles"], 1)
            self.assertEqual(pg.queries[0], mg.OUTBOX_SENTINEL_SQL)
            volumes = result["verify_clone"]["services"]["mega2-verify-clone"]["volumes"]
            self.assertEqual(volumes, ["%s:/var/lib/mega2:rw" % result["restore"]["payload_root"]])
            self.assertEqual(result["outbox"]["compose"]["services"]["mega2-verify-clone"]["volumes"], volumes)
            mounted = Path(result["restore"]["payload_root"])
            self.assertFalse((mounted / "provenance").exists())
            self.assertNotIn("provenance", "".join(volumes))

    def test_dl149_manifest_generation_mismatch_writes_zero_restore_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = write_manifest(root, generation=4, challenge_state="clean")
            archive = root / "drill.tar"
            mg.write_bundle_archive(archive, seal_drill(
                tar_bytes({"payload/var/lib/mega2/data.txt": "payload"}), generation=3))
            target = root / "restore"
            with self.assertRaises(mg.MigrateError) as caught:
                mg.run_drill_import(
                    {"archive": str(archive)},
                    drivers={"passphrase": PASSPHRASE, "work_root": tmp, "run_id": "run-gen",
                             "manifest_path": str(manifest), "target_root": str(target)},
                )
            self.assertEqual(caught.exception.code, "ARCHIVE_GENERATION_MISMATCH")
            self.assertEqual(list(root.glob("mega2-drill-workspace-*")), [])
            self.assertFalse(target.exists())
            written = 0
            if target.exists():
                written = sum(path.stat().st_size for path in target.rglob("*") if path.is_file())
            self.assertEqual(written, 0)
            with self.assertRaises(mg.MigrateError) as conflict:
                mg.run_drill_import(
                    {"archive": str(archive)},
                    drivers={"passphrase": PASSPHRASE, "work_root": tmp, "run_id": "run-conflict",
                             "manifest_path": str(manifest), "expected_generation": 3,
                             "target_root": str(target)},
                )
            self.assertEqual(conflict.exception.code, "ARCHIVE_GENERATION_MISMATCH")
            self.assertFalse(target.exists())

    def test_dl149_restore_permission_error_wipes_the_partial_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            space = self.workspace(root, {"payload/var/lib/mega2/data/payload.txt": "payload"})
            target = root / "target"

            def deny(path, mode):
                raise PermissionError("denied")

            with self.assertRaises(mg.MigrateError) as caught:
                mg.restore_drill_workspace(space, target_root=target, chmod=deny)
            self.assertEqual(caught.exception.code, "DRILL_RESTORE_PERMISSION_DENIED")
            self.assertFalse(target.exists())

    def test_dl149_existing_destination_is_preserved_and_payload_root_is_required(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "target"
            target.mkdir()
            keep = target / "keep"
            keep.write_text("old", encoding="utf-8")
            space = self.workspace(root, {"payload/var/lib/mega2/data.txt": "x"})
            with self.assertRaises(mg.MigrateError) as caught:
                mg.restore_drill_workspace(space, target_root=target)
            self.assertEqual(caught.exception.code, "DRILL_RESTORE_DESTINATION_EXISTS")
            self.assertEqual(keep.read_text(encoding="utf-8"), "old")
            other = self.workspace(root / "other", {"payload/data.txt": "x"})
            with self.assertRaises(mg.MigrateError) as missing:
                mg.restore_drill_workspace(other, target_root=root / "new")
            self.assertEqual(missing.exception.code, "DRILL_PAYLOAD_REQUIRED")
            self.assertFalse((root / "new").exists())

            archive = root / "drill.tar"
            mg.write_bundle_archive(archive, seal_drill(
                tar_bytes({"payload/var/lib/mega2/data.txt": "payload"}), generation=3))
            public = root / "public-target"
            public.mkdir()
            marker = public / "keep"
            marker.write_text("old", encoding="utf-8")
            with self.assertRaises(mg.MigrateError) as public_caught:
                mg.run_drill_import(
                    {"archive": str(archive)},
                    drivers={"passphrase": PASSPHRASE, "work_root": tmp, "run_id": "run-exist",
                             "expected_generation": 3, "target_root": str(public), "pg": FakePg()},
                )
            self.assertEqual(public_caught.exception.code, "DRILL_RESTORE_DESTINATION_EXISTS")
            self.assertEqual(marker.read_text(encoding="utf-8"), "old")

            raced = root / "raced"
            original = Path.mkdir

            def racing(self, *args, **kwargs):
                if Path(self) == raced and not raced.exists():
                    original(self, mode=0o700)
                    (raced / "keep").write_text("race", encoding="utf-8")
                    raise FileExistsError("lost creation race")
                return original(self, *args, **kwargs)

            space = self.workspace(root / "race-space", {"payload/var/lib/mega2/data.txt": "x"})
            with mock.patch.object(Path, "mkdir", racing):
                with self.assertRaises(mg.MigrateError) as race_caught:
                    mg.restore_drill_workspace(space, target_root=raced)
            self.assertEqual(race_caught.exception.code, "DRILL_RESTORE_DESTINATION_EXISTS")
            self.assertEqual((raced / "keep").read_text(encoding="utf-8"), "race")

    def test_dl149_outbox_drivers_and_live_generation_are_mandatory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "drill.tar"
            mg.write_bundle_archive(archive, seal_drill(
                tar_bytes({"payload/var/lib/mega2/data.txt": "payload"}), generation=3))
            with self.assertRaises(mg.MigrateError) as no_gen:
                mg.run_drill_import({"archive": str(archive)}, drivers={"passphrase": PASSPHRASE, "work_root": tmp, "run_id": "r"})
            self.assertEqual(no_gen.exception.code, "ARCHIVE_GENERATION_REQUIRED")
            self.assertEqual(list(root.glob("mega2-drill-workspace-*")), [])
            target = root / "restore"
            with self.assertRaises(mg.MigrateError) as no_driver:
                mg.run_drill_import({"archive": str(archive)}, drivers={
                    "passphrase": PASSPHRASE, "work_root": tmp, "run_id": "r2", "expected_generation": 3,
                    "target_root": str(target),
                })
            self.assertEqual(no_driver.exception.code, "VERIFY_CLONE_OUTBOX_DRIVERS_REQUIRED")
            self.assertFalse(target.exists())

    def test_dl149_app_front_door_keeps_cutover_closed(self):
        from deploy_local.py import app
        for argv, code in (
            (["migrate", "cutover"], "MIGRATE_CUTOVER_NOT_YET_ENABLED"),
            (["migrate", "prepare-target"], "MIGRATE_TARGET_NOT_YET_ENABLED"),
            (["migrate", "revoke-cutover"], "MIGRATE_REVOKE_CUTOVER_NOT_YET_ENABLED"),
            (["migrate", "import", "--intent=drill"], "MIGRATE_DRILL_NOT_YET_ENABLED"),
        ):
            gate, refusal = app._parse_lifecycle(argv)
            self.assertEqual(gate, code)
            self.assertIsNone(refusal)
        gate, refusal = app._parse_lifecycle(["migrate", "unfreeze", "--revoke-receipt"])
        self.assertIsNone(gate)
        self.assertIsNone(refusal)
        self.assertIn(94, app.DELIVERED_CLOSURES)

    def test_dl149_path_escape_and_duplicate_anchor_are_refused(self):
        with self.assertRaises(mg.MigrateError) as escape:
            mg._restore_destination("/tmp/drill-root", "../escape")
        self.assertEqual(escape.exception.code, "DRILL_RESTORE_PATH_ESCAPE")
        with self.assertRaises(mg.MigrateError) as duplicate:
            mg.drill_restore_plan([
                "payload/var/lib/mega2/.mega2-authority.json",
                "payload/other/.mega2-authority.json",
            ])
        self.assertEqual(duplicate.exception.code, "DRILL_RESTORE_ANCHOR_DUPLICATE")

    def test_dl149_authenticated_identity_marker_is_required_and_sibling_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sibling = root / "pg-physical-identity.json"
            sibling.write_text("{}", encoding="utf-8")
            archive = root / "drill.tar"
            mg.write_bundle_archive(archive, seal_drill(
                tar_bytes({"payload/var/lib/mega2/data.txt": "payload"}), generation=3,
                header_fields={"physical_identity_member": mg.EXPORT_IDENTITY_MEMBER},
            ))
            with self.assertRaises(mg.MigrateError) as caught:
                mg.run_drill_import(
                    {"archive": str(archive)},
                    drivers={"passphrase": PASSPHRASE, "work_root": tmp, "run_id": "run-marker",
                             "expected_generation": 3, "pg": FakePg()},
                )
            self.assertEqual(caught.exception.code, "MEGA2_IDENTITY_REBIND_UNSUPPORTED")
            clean = root / "clean.tar"
            mg.write_bundle_archive(clean, seal_drill(
                tar_bytes({"payload/var/lib/mega2/data.txt": "payload"}), generation=3,
            ))
            result = mg.run_drill_import(
                {"archive": str(clean)},
                drivers={"passphrase": PASSPHRASE, "work_root": tmp, "run_id": "run-sibling",
                         "expected_generation": 3, "pg": FakePg(), "target_root": str(root / "ok")},
            )
            self.assertTrue(result["ok"])
            self.assertTrue(sibling.is_file())

