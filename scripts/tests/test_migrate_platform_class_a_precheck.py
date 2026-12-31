"""DL-91: Class A exclusive mount preflight and the Linux six-layer D(unit) platform check."""
import io
import json
import os
import shutil
import plistlib
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import migrator as mg
from deploy_local.py import platform_probe as pp
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_migrate_export_preflight as export_tests
from _darwin_fixture import use_fixture_darwin_etc




def setUpModule():
    """No test may resolve, let alone unfreeze, a real deployment of this machine."""
    deploy = tempfile.mkdtemp()
    unittest.addModuleCleanup(shutil.rmtree, deploy, True)
    patcher = mock.patch.dict(os.environ, {"MEGA2_DEPLOY_DIR": deploy})
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


class FakeHost:
    """Records every host argv and answers scripted probes."""

    def __init__(self, answers=None):
        self.answers = list(answers or [])
        self.calls = []

    def run(self, argv):
        argv = [str(part) for part in argv]
        self.calls.append(argv)
        for needle, result in self.answers:
            if needle in " ".join(argv):
                return result(argv) if callable(result) else result
        return (1, "", "unsupported host command: %s" % " ".join(argv))

    def argvs(self):
        return [" ".join(argv) for argv in self.calls]


class ClassAPrecheckTests(unittest.TestCase):
    """DL-91: Class A exclusive mount preflight and the platform Class A check."""

    def make_mount(self, names=("data",), extra=()):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        mount = Path(holder.name) / "mp"
        mount.mkdir()
        for name in names:
            (mount / name).mkdir()
        (mount / "data" / ".mega2-owner-mega2").write_text("owner\n", encoding="utf-8")
        for name in extra:
            (mount / name).write_text("x\n", encoding="utf-8")
        return mount

    def freeze_manifest(self, mount, names=("data",), binds=None, **extra):
        entries = list(binds) if binds is not None else ["data"]
        document = {
            "schema": mg.FREEZE_MANIFEST_SCHEMA,
            "project": "mega2",
            "mount_groups": {str(mount): list(names)},
            "binds": [{"mount": str(mount), "src_path": str(Path(mount) / entry)} for entry in entries],
        }
        document.update(extra)
        return document

    def layer_roots(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        root = Path(holder.name)
        layers = [str(root / layer.lstrip("/")) for layer in pp.PERSISTENT_SYSTEMD_LAYERS]
        runs = [str(root / layer.lstrip("/")) for layer in pp.RUN_SYSTEMD_LAYERS]
        for layer in layers + runs:
            Path(layer).mkdir(parents=True)
        return root, layers, runs

    def authority_root(self):
        # The shared export fixture: a `<tmp>/secrets/mega2` root with its own
        # local authority record and label-anchored Docker evidence.
        return export_tests.TempRootMixin.make_root(self)

    def test_dl91_mount_units_follow_systemd_escape(self):
        # Expected values are the documented output of `systemd-escape -p --suffix=mount`.
        for path, unit in (
            ("/srv/data", "srv-data.mount"),
            ("/srv/my-data", "srv-my\\x2ddata.mount"),
            ("/srv/caf\u00e9", "srv-caf\\xc3\\xa9.mount"),
            ("/.hidden/a.b", "\\x2ehidden-a.b.mount"),
            ("/srv/.x", "srv-.x.mount"),
            ("/", "-.mount"),
        ):
            self.assertEqual(mg.systemd_mount_unit(path), unit)

    def test_dl91_class_a_allows_owner_markers_and_metadata_only(self):
        mount = self.make_mount(extra=(".DS_Store", "lost+found"))
        (mount / ".mega2-frozen-tx-1-data").write_text("frozen\n", encoding="utf-8")
        (mount / ".mega2-owner-mega2").write_text("ours\n", encoding="utf-8")
        proof = mg.check_mount_groups_exclusive(self.freeze_manifest(mount))
        self.assertEqual(proof["mounts"], [str(mount)])
        self.assertIn("data", proof["entries"][str(mount)])
        self.assertEqual(proof["foreign"], [])

    def test_dl91_class_a_refuses_a_foreign_entry_in_a_mount_group(self):
        mount = self.make_mount(extra=("other-project",))
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.check_mount_groups_exclusive(self.freeze_manifest(mount))
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertIn("other-project", ctx.exception.message)

    def test_dl91_class_a_refuses_a_bind_source_equal_to_the_mount_point(self):
        mount = self.make_mount()
        manifest = self.freeze_manifest(mount, binds=[str(mount)])
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.check_mount_groups_exclusive(manifest)
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        manifest = self.freeze_manifest(mount, binds=["data", "../escape"])
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.check_mount_groups_exclusive(manifest)
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")

    def test_dl91_canonical_membership_rejects_aliases_duplicates_and_foreign_owners(self):
        mount = self.make_mount()
        outside = mount.parent / "outside"
        outside.mkdir()
        link = mount / "link"
        link.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.check_mount_groups_exclusive(self.freeze_manifest(mount, names=("data", "link"), binds=["link"]))
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self_link = mount / "self"
        self_link.symlink_to(mount, target_is_directory=True)
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.check_mount_groups_exclusive(self.freeze_manifest(mount, names=("data", "self"), binds=["self"]))
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.check_mount_groups_exclusive(self.freeze_manifest(mount, names=("data",), binds=["data", "data"]))
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        nested = mount / "data" / "pg"
        nested.mkdir()
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.check_mount_groups_exclusive(self.freeze_manifest(mount, names=("data", "pg"), binds=["data/pg"]))
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.check_mount_groups_exclusive(self.freeze_manifest(mount, names=("other",), binds=["data"]))
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        (mount / ".mega2-owner-otherproj").write_text("nope\n", encoding="utf-8")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.check_mount_groups_exclusive(self.freeze_manifest(mount))
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertIn("otherproj", ctx.exception.message)

    def test_dl91_linux_precheck_refuses_a_symlinked_fstab(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        real = Path(holder.name) / "real-fstab"
        real.write_text("# fstab\n", encoding="utf-8")
        link = Path(holder.name) / "fstab"
        os.symlink(real, link)
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.linux_fstab_precheck(str(link))
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        proof = mg.linux_fstab_precheck(str(real))
        self.assertEqual(proof["fstab"], str(real))
        self.assertEqual(proof["conflicts"], [])

    def test_dl91_dropin_dir_names_cover_the_full_D_unit_family(self):
        self.assertEqual(
            pp.dropin_dir_names("srv-data.mount"),
            ["srv-data.mount.d", "srv-.mount.d", "mount.d"],
        )
        self.assertEqual(pp.dropin_dir_names("data.mount"), ["data.mount.d", "mount.d"])
        self.assertEqual(len(pp.PERSISTENT_SYSTEMD_LAYERS), 6)
        self.assertEqual(len(pp.RUN_SYSTEMD_LAYERS), 7)
        self.assertEqual(pp.PERSISTENT_SYSTEMD_LAYERS[1], "/etc/systemd/system")
        self.assertIn("/run/systemd/system", pp.RUN_SYSTEMD_LAYERS)

    def test_dl91_linux_precheck_scans_six_layers_and_run_for_mount_dropins(self):
        root, layers, runs = self.layer_roots()
        for layer in layers + runs:
            (Path(layer) / "srv-.mount.d").mkdir(parents=True)
        dropin = Path(runs[0]) / "srv-.mount.d" / "50-extra.conf"
        dropin.write_text("[Mount]\nOptions=rw,noatime\n", encoding="utf-8")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.linux_fstab_precheck(
                str(root / "absent-fstab"), unit_name="srv-data.mount", branch="fstab",
                layers=layers, extra_roots=runs,
            )
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertIn("50-extra.conf", ctx.exception.message)
        dropin.unlink()
        own = Path(layers[1]) / "srv-data.mount.d" / "99-mega2-freeze.conf"
        own.parent.mkdir(parents=True)
        own.write_text("[Mount]\nOptions=ro\n", encoding="utf-8")
        proof = mg.linux_fstab_precheck(
            str(root / "absent-fstab"), unit_name="srv-data.mount", branch="mount",
            layers=layers, extra_roots=runs,
        )
        self.assertEqual(proof["conflicts"], [])
        own.write_text("[Mount]\nOptions=rw\n", encoding="utf-8")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.linux_fstab_precheck(
                str(root / "absent-fstab"), unit_name="srv-data.mount", branch="mount",
                layers=layers, extra_roots=runs,
            )
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        own.write_text("[Mount]\nOptions=ro\n", encoding="utf-8")
        moved = Path(runs[0]) / "srv-data.mount.d" / "99-mega2-freeze.conf"
        moved.parent.mkdir(parents=True)
        moved.write_text("[Mount]\nOptions=ro\n", encoding="utf-8")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.linux_fstab_precheck(
                str(root / "absent-fstab"), unit_name="srv-data.mount", branch="mount",
                layers=layers, extra_roots=runs,
            )
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        moved.unlink()
        higher = Path(layers[0]) / "mount.d" / "99-zz-other.conf"
        higher.parent.mkdir(parents=True)
        higher.write_text("[Mount]\nOptions=rw\n", encoding="utf-8")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.linux_fstab_precheck(
                str(root / "absent-fstab"), unit_name="srv-data.mount", branch="mount",
                layers=layers, extra_roots=runs,
            )
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")

    def test_dl91_class_a_derives_a_unit_per_mount_and_refuses_symlink_dropins(self):
        mount = self.make_mount()
        other = self.make_mount(names=("data",))
        root, layers, runs = self.layer_roots()
        unit = mg.systemd_mount_unit(str(other))
        dropin_dir = Path(runs[0]) / pp.dropin_dir_names(unit)[0]
        dropin_dir.mkdir(parents=True)
        (dropin_dir / "50-x.conf").write_text("[Mount]\nOptions=rw\n", encoding="utf-8")
        manifest = {
            "schema": mg.FREEZE_MANIFEST_SCHEMA,
            "project": "mega2",
            "mount_groups": {str(mount): ["data"], str(other): ["data"]},
            "binds": [
                {"mount": str(mount), "src_path": str(mount / "data")},
                {"mount": str(other), "src_path": str(other / "data")},
            ],
        }
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.class_a_precheck(
                manifest, system="Linux", fstab_path=str(root / "absent-fstab"),
                layers=layers, extra_roots=runs,
            )
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertIn("50-x.conf", ctx.exception.message)
        (dropin_dir / "50-x.conf").unlink()
        linked = Path(runs[0]) / "mount.d"
        linked.symlink_to(root / "missing-dropins")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.linux_fstab_precheck(
                str(root / "absent-fstab"), unit_name="srv-data.mount",
                layers=layers, extra_roots=runs,
            )
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertIn("mount.d", ctx.exception.message)

    def test_dl91_probe_errors_use_storage_fence_unprovable(self):
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.linux_fstab_precheck(lstat=mock.Mock(side_effect=PermissionError("denied")))
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        root, layers, runs = self.layer_roots()
        dropin = Path(runs[0]) / "srv-data.mount.d" / "50-extra.conf"
        dropin.parent.mkdir(parents=True)
        dropin.write_bytes(b"[Mount]\nOptions=rw\n\xff\n")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.linux_fstab_precheck(
                str(root / "absent-fstab"), unit_name="srv-data.mount",
                layers=layers, extra_roots=runs,
            )
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        dropin.write_text("[Mount]\nOptions=rw\n", encoding="utf-8")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.linux_fstab_precheck(
                str(root / "absent-fstab"), unit_name="srv-data.mount",
                layers=layers, extra_roots=runs,
                reader=mock.Mock(side_effect=OSError("read failed")),
            )
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.darwin_class_a_precheck(
                {"mount_groups": {"/Volumes/Data": ["data"]}},
                host=mock.Mock(run=mock.Mock(side_effect=FileNotFoundError("diskutil"))),
            )
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")

    def test_dl91_darwin_precheck_never_calls_findmnt_or_systemctl(self):
        mount = self.make_mount()
        use_fixture_darwin_etc(self, mg, mount.parent / "darwin-etc")

        def host_result(argv):
            text = " ".join(argv)
            if "diskutil" in text and "-plist" in text:
                target = argv[-1]
                if target == "/":
                    payload = {"VolumeUUID": "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE", "MountPoint": "/"}
                else:
                    payload = {"VolumeUUID": "11111111-2222-3333-4444-555555555555", "MountPoint": "/Volumes/Data"}
                return (0, plistlib.dumps(payload).decode("utf-8"), "")
            if text == "/sbin/mount":
                return (0, "mounted", "")
            if "ps" in text and "comm=" in text:
                return (0, "/sbin/launchd\n", "")
            if "pgrep" in text:
                return (1, "", "")
            return (1, "", "unsupported")

        host = FakeHost([("", host_result)])
        proof = mg.class_a_precheck(
            self.freeze_manifest(mount), system="Darwin", host=host, fstab_path=str(mount / "absent-fstab"),
        )
        argvs = host.argvs()
        self.assertTrue(any("/usr/sbin/diskutil info -plist" in line for line in argvs))
        self.assertIn("/sbin/mount", argvs)
        self.assertFalse([line for line in argvs if "findmnt" in line or "systemctl" in line])
        self.assertEqual(proof["platform"]["mounts"], [str(mount)])
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.run_darwin_tool(host, ["findmnt", "--fstab"])
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")

    def test_dl91_every_class_a_refusal_uses_storage_fence_unprovable(self):
        mount = self.make_mount(extra=("foreign",))
        manifest = self.freeze_manifest(mount)
        clean = self.freeze_manifest(self.make_mount())
        refusals = []
        for call in (
            lambda: mg.check_mount_groups_exclusive(manifest),
            lambda: mg.class_a_precheck(clean, system="Plan9"),
            lambda: mg.mount_group_entries({"binds": []}),
        ):
            with self.assertRaises(mg.MigrateError) as ctx:
                call()
            refusals.append(ctx.exception.code)
        self.assertEqual(refusals, ["STORAGE_FENCE_UNPROVABLE"] * 3)

    def test_dl91_export_preflight_runs_class_a_before_any_write(self):
        mount = self.make_mount(extra=("foreign",))
        root_dir = self.authority_root()
        before = (root_dir / "deployment-manifest.json").read_bytes()
        _holder, layers, runs = self.layer_roots()
        kwargs = export_tests.preflight_kwargs(
            root_dir,
            pg=export_tests.FakePg(export_tests.standard_answers()),
            freeze_inputs=export_tests.freeze_inputs(
                mount_groups={str(mount): ["data"]},
                binds=[{"mount": str(mount), "src_path": str(mount / "data")}],
            ),
            class_a={"system": "Linux", "fstab_path": str(mount / "absent-fstab"), "layers": layers, "extra_roots": runs},
        )
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.migrate_export_preflight(**kwargs)
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertEqual((root_dir / "deployment-manifest.json").read_bytes(), before)
        self.assertFalse(mg.freeze_state_path(root_dir).exists())
        clean = self.make_mount()
        ok_root = self.authority_root()
        ok = mg.migrate_export_preflight(**export_tests.preflight_kwargs(
            ok_root,
            pg=export_tests.FakePg(export_tests.standard_answers()),
            freeze_inputs=export_tests.freeze_inputs(
                mount_groups={str(clean): ["data"]},
                binds=[{"mount": str(clean), "src_path": str(clean / "data")}],
            ),
            class_a={"system": "Linux", "fstab_path": str(clean / "absent-fstab"), "layers": layers, "extra_roots": runs},
        ))
        self.assertEqual(ok["class_a"]["stage"], "class-a-precheck")
        self.assertEqual(len(ok["class_a"]["platform"]["units"]), 1)

    def test_dl91_cli_export_and_unfreeze_are_open_post_127(self):
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(mg.migrate_cli(["export", "--intent=cutover"], out=out, err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "CUTOVER_BUNDLE_REQUIRED")
        self.assertNotIn("MIGRATE_CUTOVER_NOT_YET_ENABLED", err.getvalue())
        err = io.StringIO()
        self.assertEqual(mg.migrate_cli(["export", "--intent=drill"], out=out, err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "DRILL_CONSISTENT_SOURCE_REQUIRED")
        self.assertNotIn("MIGRATE_EXPORT_NOT_YET_ENABLED", err.getvalue())
        err = io.StringIO()
        self.assertEqual(mg.migrate_cli(["unfreeze"], out=out, err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_DRIVERS_REQUIRED")
        self.assertEqual(out.getvalue(), "")
        with mock.patch.object(mg, "MIGRATE_CUTOVER_EXPORT_CLI_OPEN", False):
            err = io.StringIO()
            self.assertEqual(mg.migrate_cli(["export", "--intent=cutover"], out=out, err=err), 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_CUTOVER_NOT_YET_ENABLED")
        with mock.patch.object(mg, "MIGRATE_UNFREEZE_CLI_OPEN", False):
            err = io.StringIO()
            self.assertEqual(mg.migrate_cli(["unfreeze"], out=out, err=err), 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_UNFREEZE_NOT_YET_ENABLED")


class MigrateCliEntryTests(unittest.TestCase):
    """GC-06: migrate helpers are reached from the real installer CLI (open post-127)."""

    def test_dl91_deploy_local_migrate_export_is_wired(self):
        script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        env = export_tests.isolated_cli_env(self)
        proc = subprocess.run(
            [str(script), "--non-interactive", "migrate", "export", "--intent=cutover"],
            capture_output=True, text=True, check=False, env=env,
        )
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("CUTOVER_BUNDLE_REQUIRED", proc.stderr)
        self.assertNotIn("MIGRATE_CUTOVER_NOT_YET_ENABLED", proc.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)
        drill = subprocess.run(
            [str(script), "--non-interactive", "migrate", "export", "--intent=drill"],
            capture_output=True, text=True, check=False, env=env,
        )
        self.assertEqual(drill.returncode, 2)
        self.assertIn("DRILL_CONSISTENT_SOURCE_REQUIRED", drill.stderr)
        self.assertNotIn("MIGRATE_EXPORT_NOT_YET_ENABLED", drill.stderr)

    def test_dl91_deploy_local_migrate_unfreeze_is_wired(self):
        script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        proc = subprocess.run(
            [str(script), "--non-interactive", "migrate", "unfreeze"],
            capture_output=True, text=True, check=False, env=export_tests.isolated_cli_env(self),
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("MIGRATE_DRIVERS_REQUIRED", proc.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)
