"""DL-34: `migrate import --intent=drill` authenticated unpack, `DRILL_ARCHIVE_REQUIRED`,
the verified `DEP-DL-07` rebind refusal and the isolated `verify-clone`."""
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
MASTER_SALT = b"m" * 16
ENC_SALT = b"e" * 8
SYSTEM_ID = "7300000000000000001"
PINNED_IMAGE = "mega2@sha256:" + ("ab" * 32)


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


def seal_drill(plaintext, *, kind="drill", generation=0, tamper=None, identity_marker=False):
    header_fields = {"bundle_kind": kind, "source_generation": generation, "project": "mega2"}
    if identity_marker:
        header_fields["physical_identity_member"] = mg.EXPORT_IDENTITY_MEMBER
    envelope = mg.seal_bundle(
        plaintext=plaintext, passphrase=PASSPHRASE, master_salt=MASTER_SALT, enc_salt=ENC_SALT,
        header_fields=header_fields,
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
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def clean_drivers(root, **overrides):
    """A driver set bound to one clean manifest inside `root`."""
    manifest = write_manifest(root)
    drivers = {"passphrase": PASSPHRASE, "manifest_path": str(manifest)}
    drivers.update(overrides)
    return drivers


class IdentityPg:
    """Answers the identity catalogs and the managed prepared-transaction count."""

    def __init__(self, managed_dbs=("mega2",)):
        self.managed_dbs = list(managed_dbs)
        self.queries = []

    def query(self, sql, params=()):
        self.queries.append((sql, tuple(params)))
        if "pg_control_system" in sql:
            return [{"system_identifier": SYSTEM_ID}]
        if "storage_route_metadata_family" in sql:
            return [{"datname": params[0], "oid": 16391, "binding_triggers": 1, "metadata_namespaces": 1}]
        if "pg_prepared_xacts" in sql:
            return []
        return []


class Sentinel:
    def __init__(self, value="W"):
        self.value = value

    def digest(self):
        return self.value


class Driver:
    """Recording docker driver with a configurable exit code."""

    def __init__(self, rc=22, out="", err="PG_IDENTITY_METADATA_MISMATCH"):
        self.rc = rc
        self.out = out
        self.err = err
        self.calls = []

    def run(self, *argv):
        self.calls.append(tuple(str(item) for item in argv))
        return self.rc, self.out, self.err


class D34DrillUnpackTests(unittest.TestCase):
    """DL-34: authenticated unpack, archive gate, verified rebind gate and the isolated clone."""

    def unpack(self, root, plaintext, *, run_id="run-1", **kwargs):
        archive = Path(root) / "drill.tar"
        mg.write_bundle_archive(archive, seal_drill(plaintext, **kwargs))
        return mg.open_drill_archive(archive, passphrase=PASSPHRASE, work_root=root, run_id=run_id)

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
            symlinked = tar_bytes({"payload/ok.txt": "ok"}, raw_members=[("payload/link", tarfile.SYMTYPE)])
            with self.assertRaises(mg.MigrateError) as caught:
                self.unpack(root, symlinked, run_id="run-sym")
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
            missing = root / "absent.tar"
            with self.assertRaises(mg.MigrateError) as caught:
                mg.open_drill_archive(missing, passphrase=PASSPHRASE, work_root=root, run_id="run-2")
            self.assertEqual(caught.exception.code, "DRILL_ARCHIVE_REQUIRED")

    def test_dl34_malformed_envelopes_are_refused_before_authentication(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drivers = clean_drivers(root, work_root=str(root), run_id="run-bad")
            cases = {
                "array.json": "[]",
                "no-header.json": json.dumps({"raw_ciphertext": "00"}),
                "not-hex.json": json.dumps({"header": {"bundle_kind": "drill"}, "raw_ciphertext": "zz"}),
            }
            for name, body in sorted(cases.items()):
                path = root / name
                path.write_text(body, encoding="utf-8")
                out, err = io.StringIO(), io.StringIO()
                code = mg.drill_import_command({"archive": str(path)}, drivers=drivers, out=out, err=err)
                self.assertEqual(code, 2, name)
                self.assertEqual(json.loads(err.getvalue())["error"]["code"], "DRILL_ARCHIVE_REQUIRED", name)
                self.assertEqual(list(root.glob("mega2-drill-workspace-*")), [], name)

    def test_dl34_drill_import_refuses_a_frozen_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            frozen = write_manifest(root, challenge_state="cutover-frozen")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.migrate_import_drill_authority(frozen)
            self.assertEqual(caught.exception.code, "AUTHORITY_STATE_BLOCKED")
            for state in ("clean", "active", "cutover_committed"):
                path = write_manifest(root / state, challenge_state=state)
                info = mg.migrate_import_drill_authority(path)
                self.assertTrue(info["allowed"], state)
                self.assertEqual(info["op"], "migrate_import_drill")
            pending = write_manifest(root / "pending", challenge_state="PENDING")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.migrate_import_drill_authority(pending)
            self.assertEqual(caught.exception.code, "AUTHORITY_STATE_BLOCKED")

    def test_dl34_split_state_roots_refuse_the_import(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deploy = root / "deploy"
            xdg = root / "xdg"
            clean_root = deploy / "secrets" / "mega2"
            frozen_root = xdg / "mega2" / "secrets" / "mega2"
            clean_root.mkdir(parents=True)
            frozen_root.mkdir(parents=True)
            write_manifest(clean_root, challenge_state="clean")
            write_manifest(frozen_root, challenge_state="cutover-frozen")
            archive = root / "drill.tar"
            mg.write_bundle_archive(archive, seal_drill(tar_bytes({"payload/data.txt": "x"})))
            environ = {"MEGA2_DEPLOY_DIR": str(deploy), "XDG_CONFIG_HOME": str(xdg),
                       "HOME": str(root / "empty-home")}
            with mock.patch.dict(os.environ, environ, clear=False):
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.run_drill_import({"archive": str(archive)},
                                        drivers={"passphrase": PASSPHRASE, "work_root": str(root),
                                                 "run_id": "run-split"})
            self.assertEqual(caught.exception.code, "AUTHORITY_STATE_BLOCKED")
            self.assertEqual(list(root.glob("mega2-drill-workspace-*")), [])
            self.assertTrue((frozen_root / mf.MANIFEST_NAME).is_file())

    def test_dl34_import_without_any_state_root_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "drill.tar"
            mg.write_bundle_archive(archive, seal_drill(tar_bytes({"payload/data.txt": "x"})))
            environ = {"MEGA2_DEPLOY_DIR": str(root / "absent-deploy"),
                       "XDG_CONFIG_HOME": str(root / "absent-xdg"),
                       "HOME": str(root / "absent-home")}
            with mock.patch.dict(os.environ, environ, clear=False):
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.run_drill_import({"archive": str(archive)},
                                        drivers={"passphrase": PASSPHRASE, "work_root": str(root),
                                                 "run_id": "run-noroot"})
            self.assertEqual(caught.exception.code, "DRILL_AUTHORITY_ROOT_REQUIRED")
            self.assertEqual(list(root.glob("mega2-drill-workspace-*")), [])

    def test_dl34_physical_identity_archive_needs_dep_dl_07_support(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "drill.tar"
            plaintext = tar_bytes({"payload/pg-physical-identity.json": "{}", "payload/data.txt": "x"})
            mg.write_bundle_archive(archive, seal_drill(plaintext))
            drivers = clean_drivers(root, work_root=str(root), run_id="run-3")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.run_drill_import({"archive": str(archive)}, drivers=drivers)
            self.assertEqual(caught.exception.code, "MEGA2_IDENTITY_REBIND_UNSUPPORTED")
            self.assertEqual(list(root.glob("mega2-drill-workspace-*")), [])
            result = mg.run_drill_import({"archive": str(archive)},
                                         drivers=dict(drivers, identity_rebind_support=True))
            self.assertTrue(result["ok"])
            self.assertIn("payload/pg-physical-identity.json", result["members"])
            self.assertEqual(os.stat(result["workspace"]).st_mode & 0o777, 0o700)

    def test_dl34_authenticated_marker_alone_refuses_before_unpacking(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "drill.tar"
            plaintext = tar_bytes({"payload/data.txt": "no identity member here"})
            mg.write_bundle_archive(archive, seal_drill(plaintext, identity_marker=True))
            drivers = clean_drivers(root, work_root=str(root), run_id="run-marker")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.run_drill_import({"archive": str(archive)}, drivers=drivers)
            self.assertEqual(caught.exception.code, "MEGA2_IDENTITY_REBIND_UNSUPPORTED")
            self.assertEqual(list(root.glob("mega2-drill-workspace-*")), [])
            self.assertEqual(sorted(p.name for p in root.iterdir() if p.is_dir()), [])

    def test_dl34_producer_bundle_is_refused_before_startup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out_dir = root / "export"
            out_dir.mkdir()
            result = mg.run_drill_export(
                options={"intent": "drill", "quiesce_briefly": True},
                out_dir=out_dir,
                project="mega2",
                pg=IdentityPg(("mega2",)),
                managed_dbs=("mega2",),
                passphrase=PASSPHRASE,
                master_salt=MASTER_SALT,
                enc_salt=ENC_SALT,
                header_fields={"source_deployment_id": "dep-0001", "freeze_seq": 2},
                storage_probes={"pg": Sentinel("P"), "redis": Sentinel("R"), "rustfs": Sentinel("S")},
                pg_generation=5,
                storage_generation=5,
                snapshot_fn=lambda: b"quiesced-snapshot",
                tx_id="tx-dl34",
            )
            self.assertEqual(result["bundle_kind"], "drill")
            bundle = json.loads((out_dir / mg.EXPORT_BUNDLE_MEMBER).read_text(encoding="utf-8"))
            self.assertEqual(bundle["header"]["physical_identity_member"], mg.EXPORT_IDENTITY_MEMBER)
            archive = root / "drill.tar"
            mg.write_bundle_archive(archive, bundle)
            drivers = clean_drivers(root, work_root=str(root), run_id="run-producer")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.run_drill_import({"archive": str(archive)}, drivers=drivers)
            self.assertEqual(caught.exception.code, "MEGA2_IDENTITY_REBIND_UNSUPPORTED")
            self.assertEqual(list(root.glob("mega2-drill-workspace-*")), [])
            imported = mg.run_drill_import({"archive": str(archive)},
                                           drivers=dict(drivers, identity_rebind_support=True))
            self.assertTrue(imported["ok"])
            self.assertIn(mg.EXPORT_IDENTITY_MEMBER, imported["members"])
            self.assertIn("snapshot.bin", imported["members"])

    def test_dl34_pinned_pull_never_rebind_is_verified(self):
        members = ["payload/pg-physical-identity.json"]
        header = {"final_snapshot_sha256": "cd" * 32}
        with self.assertRaises(mg.MigrateError) as caught:
            mg.assert_target_rebind_refused(members=members, target_server_address="10.0.0.9",
                                            image=PINNED_IMAGE)
        self.assertEqual(caught.exception.code, "DRILL_REBIND_DRIVER_REQUIRED")
        with self.assertRaises(mg.MigrateError) as caught:
            mg.assert_target_rebind_refused(members=members, target_server_address="10.0.0.9",
                                            image="mega2:verify-clone", docker=Driver())
        self.assertEqual(caught.exception.code, "DRILL_IMAGE_PIN_REQUIRED")
        with self.assertRaises(mg.MigrateError) as caught:
            mg.assert_target_rebind_refused(members=members, target_server_address="10.0.0.9",
                                            image=PINNED_IMAGE, pull="always", docker=Driver())
        self.assertEqual(caught.exception.code, "DRILL_PULL_POLICY_REQUIRED")
        with self.assertRaises(mg.MigrateError) as caught:
            mg.assert_target_rebind_refused(members=members, target_server_address="10.0.0.9",
                                            image=PINNED_IMAGE, docker=Driver(), header={})
        self.assertEqual(caught.exception.code, "DRILL_REBIND_IDENTITY_REQUIRED")
        self.assertIsNone(mg.assert_target_rebind_refused(members=["payload/data.txt"],
                                                          target_server_address="10.0.0.9",
                                                          image=PINNED_IMAGE, docker=Driver()))
        for rc, expected in ((22, "DRILL_TARGET_REBIND_REFUSED"), (23, "DRILL_TARGET_REBIND_REFUSED"),
                             (0, "DRILL_TARGET_REBIND_UNEXPECTED"),
                             (125, "DRILL_REBIND_VERIFICATION_UNAVAILABLE")):
            driver = Driver(rc=rc)
            with self.assertRaises(mg.MigrateError) as caught:
                mg.assert_target_rebind_refused(members=members, target_server_address="10.0.0.9",
                                                image=PINNED_IMAGE, docker=driver, header=header)
            self.assertEqual(caught.exception.code, expected, rc)
            argv = driver.calls[0]
            self.assertEqual(argv[:4], ("run", "--rm", "--pull", "never"))
            self.assertEqual(argv[4:7], ("--network", "none", "--entrypoint"))
            self.assertEqual(argv[7], "mega2")
            self.assertEqual(argv[8], PINNED_IMAGE)
            self.assertEqual(argv[9:12], ("service", "rebind-storage-identity", "--target-server-address"))
            self.assertEqual(argv[12], "10.0.0.9")
            self.assertEqual(argv[13:15], ("--expected-identity-json", "cd" * 32))
            self.assertEqual(len(driver.calls), 1)

    def test_dl34_rebind_refusal_through_the_pipeline_wipes_the_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "drill.tar"
            plaintext = tar_bytes({"payload/pg-physical-identity.json": "{}", "payload/data.txt": "x"})
            mg.write_bundle_archive(archive, seal_drill(plaintext))
            driver = Driver(rc=22)
            drivers = clean_drivers(root, work_root=str(root), run_id="run-rebind",
                                    identity_rebind_support=True, target_server_address="10.0.0.9",
                                    image=PINNED_IMAGE, docker=driver)
            with self.assertRaises(mg.MigrateError) as caught:
                mg.run_drill_import({"archive": str(archive)}, drivers=drivers)
            self.assertEqual(caught.exception.code, "DRILL_TARGET_REBIND_REFUSED")
            self.assertEqual(list(root.glob("mega2-drill-workspace-*")), [])
            self.assertEqual(len(driver.calls), 1)

    def test_dl34_verify_clone_holds_internal_isolation(self):
        compose = mg.verify_clone_compose("mega2", image=PINNED_IMAGE)
        self.assertTrue(mg.verify_clone_is_isolated(compose))
        self.assertTrue(compose["networks"]["verify-clone-internal"]["internal"])
        service = compose["services"]["mega2-verify-clone"]
        self.assertEqual(service["environment"]["MEGA2_OUTBOX_DISABLED"], "1")
        self.assertEqual(service["environment"]["MEGA2_VERIFY_CLONE"], "1")
        exposed = json.loads(json.dumps(compose))
        exposed["services"]["mega2-verify-clone"]["ports"] = ["8080:8080"]
        self.assertFalse(mg.verify_clone_is_isolated(exposed))
        hosted = json.loads(json.dumps(compose))
        hosted["services"]["mega2-verify-clone"]["network_mode"] = "host"
        self.assertFalse(mg.verify_clone_is_isolated(hosted))
        external = json.loads(json.dumps(compose))
        external["networks"]["verify-clone-internal"]["internal"] = False
        self.assertFalse(mg.verify_clone_is_isolated(external))
        missing_network = json.loads(json.dumps(compose))
        del missing_network["services"]["mega2-verify-clone"]["networks"]
        self.assertFalse(mg.verify_clone_is_isolated(missing_network))
        missing_outbox = json.loads(json.dumps(compose))
        del missing_outbox["services"]["mega2-verify-clone"]["environment"]["MEGA2_OUTBOX_DISABLED"]
        self.assertFalse(mg.verify_clone_is_isolated(missing_outbox))

    def test_dl34_pipeline_isolation_guard_wipes_the_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "drill.tar"
            mg.write_bundle_archive(archive, seal_drill(tar_bytes({"payload/data.txt": "x"})))
            drivers = clean_drivers(root, work_root=str(root), run_id="run-isolation")
            leaky = mg.verify_clone_compose("mega2", image=PINNED_IMAGE)
            leaky["services"]["mega2-verify-clone"]["ports"] = ["8080:8080"]
            with mock.patch.object(mg, "verify_clone_compose", return_value=leaky):
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.run_drill_import({"archive": str(archive)}, drivers=drivers)
            self.assertEqual(caught.exception.code, "VERIFY_CLONE_ISOLATION")
            self.assertEqual(list(root.glob("mega2-drill-workspace-*")), [])

    def test_dl34_drill_import_cli_stays_closed(self):
        out, err = io.StringIO(), io.StringIO()
        code = mg.migrate_cli(["import", "--intent=drill", "/nonexistent"], out=out, err=err)
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_DRILL_NOT_YET_ENABLED")
        err = io.StringIO()
        code = mg.migrate_cli(["import", "--intent=drill"], out=out, err=err)
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_DRILL_NOT_YET_ENABLED")
        self.assertFalse(mg.migrate_gate_state()["migrate import drill"])
        with mock.patch.object(mg, "MIGRATE_DRILL_CLI_OPEN", True):
            err = io.StringIO()
            code = mg.migrate_cli(["import", "--intent=drill"], out=out, err=err)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "DRILL_ARCHIVE_REQUIRED")
        err = io.StringIO()
        code = mg.migrate_cli(["import", "--intent=cutover"], out=out, err=err)
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_CUTOVER_NOT_YET_ENABLED")
        self.assertTrue(mg.migrate_gate_state()["migrate unfreeze"])

    def test_dl34_workspace_collision_never_deletes_the_winner(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = mg.drill_workspace(root, run_id="same")
            marker = first / "marker"
            marker.write_text("keep", encoding="utf-8")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.drill_workspace(root, run_id="same")
            self.assertEqual(caught.exception.code, "DRILL_WORKSPACE_COLLISION")
            self.assertEqual(marker.read_text(encoding="utf-8"), "keep")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.drill_workspace(root, run_id="../escape")
            self.assertEqual(caught.exception.code, "DRILL_RUN_ID_UNSAFE")

    def test_dl34_workspace_collision_at_mkdir_keeps_the_competitor(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real_mkdir = os.mkdir
            winner = root / "mega2-drill-workspace-race"

            def racing_mkdir(path, mode=0o777, *args, **kwargs):
                target = str(path)
                if target.endswith("mega2-drill-workspace-race"):
                    real_mkdir(target, 0o700)
                    (Path(target) / "marker").write_text("winner", encoding="utf-8")
                    raise FileExistsError(17, "File exists", target)
                return real_mkdir(path, mode, *args, **kwargs)

            with mock.patch.object(mg.os, "mkdir", racing_mkdir):
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.drill_workspace(root, run_id="race")
            self.assertEqual(caught.exception.code, "DRILL_WORKSPACE_COLLISION")
            self.assertTrue(winner.is_dir())
            self.assertEqual((winner / "marker").read_text(encoding="utf-8"), "winner")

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

    def test_dl34_default_run_id_and_owned_work_root_are_handled(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "drill.tar"
            mg.write_bundle_archive(archive, seal_drill(tar_bytes({"payload/data.txt": "x"})))
            drivers = clean_drivers(root)
            result = mg.run_drill_import({"archive": str(archive)}, drivers=drivers)
            self.assertTrue(result["run_id"].startswith("drill-"))
            self.assertTrue(Path(result["workspace"]).is_dir())
            self.assertEqual(os.stat(result["workspace"]).st_mode & 0o777, 0o700)
            created = []
            real_mkdtemp = tempfile.mkdtemp

            def recording_mkdtemp(*args, **kwargs):
                path = real_mkdtemp(*args, **kwargs)
                created.append(path)
                return path

            bad = root / "bad.tar"
            mg.write_bundle_archive(bad, seal_drill(tar_bytes({"payload/data.txt": "x"}), tamper="mac"))
            with mock.patch.object(mg.tempfile, "mkdtemp", recording_mkdtemp):
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.run_drill_import({"archive": str(bad)}, drivers=clean_drivers(root / "second"))
            self.assertEqual(caught.exception.code, "BUNDLE_MAC_MISMATCH")
            self.assertEqual(len(created), 1)
            self.assertFalse(Path(created[0]).exists())

    def test_dl34_extraction_failure_after_one_write_wipes_partial_plaintext(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "drill.tar"
            mg.write_bundle_archive(archive, seal_drill(tar_bytes({"a.txt": "first", "b.txt": "second"})))
            original = mg.tarfile.TarFile.extract
            seen = []

            def flaky(self, member, path="", *args, **kwargs):
                seen.append(str(member.name))
                if len(seen) == 2:
                    raise OSError("no space left on device")
                return original(self, member, path, *args, **kwargs)

            with mock.patch.object(mg.tarfile.TarFile, "extract", flaky):
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.open_drill_archive(archive, passphrase=PASSPHRASE, work_root=root, run_id="run-1")
            self.assertEqual(caught.exception.code, "ARCHIVE_TAR_UNSAFE")
            self.assertEqual(seen, ["a.txt", "b.txt"])
            self.assertEqual(list(root.glob("mega2-drill-workspace-*")), [])

    def test_dl34_duplicate_and_case_folded_destinations_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cases = {
                "run-dot": tar_bytes({"payload/a": "first", "payload/./a": "second"}),
                "run-case": tar_bytes({"payload/OK.txt": "first", "payload/ok.txt": "second"}),
                "run-tree": tar_bytes({"a": "file", "a/b": "second"}),
            }
            for run_id, plaintext in sorted(cases.items()):
                archive = root / ("%s.tar" % run_id)
                mg.write_bundle_archive(archive, seal_drill(plaintext))
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.open_drill_archive(archive, passphrase=PASSPHRASE, work_root=root, run_id=run_id)
                self.assertEqual(caught.exception.code, "ARCHIVE_TAR_UNSAFE", run_id)
                self.assertEqual(list(root.glob("mega2-drill-workspace-*")), [], run_id)

    def test_dl34_keyboard_interrupt_wipes_and_reraises(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "drill.tar"
            mg.write_bundle_archive(archive, seal_drill(tar_bytes({"payload/data.txt": "x"})))
            with mock.patch.object(mg, "open_bundle", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    mg.open_drill_archive(archive, passphrase=PASSPHRASE, work_root=root, run_id="run-int")
            self.assertEqual(list(root.glob("mega2-drill-workspace-*")), [])
            with mock.patch.object(mg, "open_bundle", side_effect=ValueError("not a bundle")):
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.open_drill_archive(archive, passphrase=PASSPHRASE, work_root=root, run_id="run-val")
            self.assertEqual(caught.exception.code, "DRILL_ARCHIVE_REQUIRED")
            self.assertEqual(list(root.glob("mega2-drill-workspace-*")), [])
