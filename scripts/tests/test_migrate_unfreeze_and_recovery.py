"""DL-51: unauthenticated per-group unfreeze gate, shared unfreeze_lvm_group_rw and the host fstab restore."""
import fcntl
import hashlib
import io
import json
import os
import stat
import sys
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import backup_restore as br
from deploy_local.py import manifest as mf
from deploy_local.py import migrator as mg
from deploy_local.py import platform_probe as pp

CONTROL_ROLES = ("mega2_admin", "mega2_export")
MANAGED_ROLES = ("mega2_app", "views_app")
MANAGED_DBS = ("mega2", "views")
UNRELATED_DB = "unrelated"


def manifest_doc(root=None, **overrides):
    document = {
        "schema_version": 1,
        "manifest_version": 1,
        "project": "mega2",
        "deployment_id": "dep-0001",
        "authority_root": str(root) if root is not None else "",
        "generation": 3,
        "authority_tx_id": 0,
        "challenge_state": "clean",
        "active_grant": None,
        "pinned_images": {},
    }
    document.update(overrides)
    return document


def write_manifest(root, **overrides):
    path = Path(root) / "deployment-manifest.json"
    path.write_text(json.dumps(manifest_doc(root, **overrides)), encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def freeze_services():
    return {
        "mega2": {
            "service": "mega2", "existed": True, "cid": "cid-mega2", "image_ref": "mega2:latest",
            "image_id": "sha256:mega2", "repo_digests": ["mega2@sha256:mega2"],
            "rollback_tag": mg.freeze_rollback_tag("tx-1", "mega2"), "rendered_compose_sha256": "0" * 64,
            "was_running": True, "restart_policy": "unless-stopped", "max_retry_count": 0,
        },
        "redis": {
            "service": "redis", "existed": True, "cid": "cid-redis", "image_ref": "redis:latest",
            "image_id": "sha256:redis", "repo_digests": ["redis@sha256:redis"],
            "rollback_tag": mg.freeze_rollback_tag("tx-1", "redis"), "rendered_compose_sha256": "1" * 64,
            "was_running": False, "restart_policy": "no", "max_retry_count": 0,
        },
        "website": mg.absent_service_tuple("website"),
    }


def pg_lock_state():
    return {
        "apply_order": ["mega2", "views"],
        "lock_phase": "unmodified",
        "maintenance_db": "postgres",
        "databases": {
            "mega2": {"orig_managed_db_acl": None, "orig_managed_db_settings": [],
                      "public_connect": False, "role_connect": {"mega2_app": True, "views_app": False}},
            "views": {"orig_managed_db_acl": None, "orig_managed_db_settings": [],
                      "public_connect": True, "role_connect": {}},
        },
    }


def freeze_document():
    manifest = {
        "external_pg": {"lock_state": pg_lock_state()},
        "mount_groups": {},
        "binds": [],
        "ports": {},
    }
    document = mg.build_pre_freeze_state(
        tx_id="tx-1", project="mega2", freeze_seq=7, services=freeze_services(), freeze_manifest=manifest,
    )
    document["rollback_tags"] = {
        "mega2": mg.freeze_rollback_tag("tx-1", "mega2"),
        "redis": mg.freeze_rollback_tag("tx-1", "redis"),
    }
    return document


class TempRootMixin:
    """A temporary authority root with a manifest on disk."""

    def make_root(self, **manifest_overrides):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        root = Path(holder.name)
        os.chmod(root, 0o700)
        write_manifest(root, **manifest_overrides)
        return root


class FakeHost:
    """Records every host argv and answers `lvs` / `systemctl` style probes."""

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


class MigrateUnfreezeAndRecoveryTests(TempRootMixin, unittest.TestCase):
    """DL-51: the unfreeze gate, `unfreeze_lvm_group_rw` and the fstab restore."""

    def lvm_host(self, uuid="lv-uuid-1", attr_before="-ri-a-----", getro_before="1",
                 attr_after="-wi-a-----", getro_after="0"):
        attrs = [attr_before, attr_after]

        def lvs_output(argv):
            attr = attrs.pop(0) if len(attrs) > 1 else attrs[0]
            if "lv_uuid,lv_attr" in argv:
                return (0, "  %s %s\n" % (uuid, attr), "")
            return (0, "  %s\n" % attr, "")

        block = {"getro": [getro_before, getro_after]}

        def blockdev_output(argv):
            value = block["getro"].pop(0) if len(block["getro"]) > 1 else block["getro"][0]
            return (0, value + "\n", "")

        return FakeHost(answers=[
            ("lvchange", (0, "", "")),
            ("lvs", lvs_output),
            ("blockdev", blockdev_output),
        ])

    def test_dl51_unfreeze_gate_allows_only_an_ungranted_freeze(self):
        root = self.make_root(challenge_state="cutover-frozen")
        info = mg.unfreeze_authority(root / "deployment-manifest.json", str(root))
        self.assertTrue(info["allowed"])
        granted = self.make_root(challenge_state="cutover-frozen", active_grant={"grant_tx_id": "g-1"})
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.unfreeze_authority(granted / "deployment-manifest.json", str(granted))
        self.assertEqual(ctx.exception.code, "AUTHORITY_STATE_BLOCKED")
        clean = self.make_root(challenge_state="clean")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.unfreeze_authority(clean / "deployment-manifest.json", str(clean))
        self.assertEqual(ctx.exception.code, "AUTHORITY_STATE_BLOCKED")
        class_b = self.make_root(challenge_state="freezing_failed")
        self.assertTrue(mg.unfreeze_authority(class_b / "deployment-manifest.json", str(class_b))["allowed"])

    def test_dl51_unfreeze_lvm_group_rw_switches_the_volume_writable(self):
        host = self.lvm_host()
        result = mg.unfreeze_lvm_group_rw({"lv_path": "/dev/vg0/data", "lv_uuid": "lv-uuid-1"}, host=host)
        self.assertTrue(result["writable"])
        self.assertEqual(result["getro"], 0)
        self.assertEqual(result["lv_attr"], "-wi-a-----")
        self.assertEqual(result["lv_attr"][1], "w")
        self.assertIn("lvchange --permission rw /dev/vg0/data", host.argvs())
        self.assertTrue(any(line.startswith("blockdev --getro ") for line in host.argvs()))

    def test_dl51_unfreeze_lvm_refuses_a_uuid_mismatch(self):
        host = self.lvm_host(uuid="other-uuid")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.unfreeze_lvm_group_rw({"lv_path": "/dev/vg0/data", "lv_uuid": "lv-uuid-1"}, host=host)
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertFalse([line for line in host.argvs() if line.startswith("lvchange")])

    def test_dl51_unfreeze_lvm_refuses_a_split_read_write_reading(self):
        split = self.lvm_host(attr_before="-ri-a-----", getro_before="0")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.unfreeze_lvm_group_rw({"lv_path": "/dev/vg0/data", "lv_uuid": "lv-uuid-1"}, host=split)
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertIn("disagree", ctx.exception.message)
        stuck = self.lvm_host(attr_after="-ri-a-----", getro_after="0")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.unfreeze_lvm_group_rw({"lv_path": "/dev/vg0/data", "lv_uuid": "lv-uuid-1"}, host=stuck)
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")

    def test_dl51_fstab_restore_keeps_foreign_entries_and_the_vifs_header(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        directory = Path(holder.name)
        fstab = directory / "fstab"
        fstab.write_text(
            "#\n# Warning - this file should only be modified with vifs(8)\n#\n"
            "UUID=OTHER /other apfs rw\n"
            "UUID=AAA /srv/data apfs ro\n",
            encoding="utf-8",
        )
        victim = directory / "victim"
        victim.write_text("do-not-touch\n", encoding="utf-8")
        planted = directory / "fstab.tmp"
        os.symlink(str(victim), str(planted))
        owned = [{"volume_uuid": "AAA", "mount_point": "/srv/data", "fs_type": "apfs", "options": "ro"}]
        result = mg.restore_fstab_host(str(fstab), owned, created_by_mega2=True)
        self.assertFalse(result["removed"])
        self.assertTrue(result["vifs_header_kept"])
        self.assertEqual(result["removed_entries"], ["UUID=AAA /srv/data apfs ro"])
        written = fstab.read_text(encoding="utf-8")
        self.assertIn("UUID=OTHER /other apfs rw", written)
        self.assertIn("Warning - this file should only be modified with vifs(8)", written)
        self.assertNotIn("UUID=AAA /srv/data", written)
        self.assertEqual(victim.read_text(encoding="utf-8"), "do-not-touch\n")
        self.assertTrue(planted.is_symlink())
        self.assertEqual(
            [path.name for path in directory.iterdir() if path.name.endswith(".tmp") and path.name != "fstab.tmp"],
            [],
        )
        owned_only = directory / "fstab-own"
        owned_only.write_text("#\n# Warning - this file should only be modified with vifs(8)\n#\n"
                              "UUID=AAA /srv/data apfs ro\n", encoding="utf-8")
        removed = mg.restore_fstab_host(str(owned_only), owned, created_by_mega2=True)
        self.assertTrue(removed["removed"])
        self.assertFalse(owned_only.exists())

    def test_dl51_fstab_restore_refuses_an_external_conflicting_entry(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        fstab = Path(holder.name) / "fstab"
        fstab.write_text("UUID=EVIL /srv/data apfs rw\n", encoding="utf-8")
        before = fstab.read_bytes()
        owned = [{"volume_uuid": "AAA", "mount_point": "/srv/data", "fs_type": "apfs", "options": "ro"}]
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.restore_fstab_host(str(fstab), owned, created_by_mega2=False)
        self.assertEqual(ctx.exception.code, "FSTAB_ENTRY_CONFLICT")
        self.assertIn("external fstab entry conflicts", ctx.exception.message)
        self.assertEqual(fstab.read_bytes(), before)

    def test_dl51_unfreeze_lvm_is_idempotent_and_requires_getro_zero(self):
        # Already writable: lvchange must not run, but the proof still holds.
        host = self.lvm_host(attr_before="-wi-a-----", getro_before="0")
        result = mg.unfreeze_lvm_group_rw({"lv_path": "/dev/vg0/data", "lv_uuid": "lv-uuid-1"}, host=host)
        self.assertTrue(result["writable"])
        self.assertEqual(result["getro"], 0)
        self.assertFalse([line for line in host.argvs() if line.startswith("lvchange")])
        stuck = self.lvm_host(attr_after="-wi-a-----", getro_after="1")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.unfreeze_lvm_group_rw({"lv_path": "/dev/vg0/data", "lv_uuid": "lv-uuid-1"}, host=stuck)
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")

    def test_dl51_restore_puts_back_the_original_fstab_line(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        fstab = Path(holder.name) / "fstab"
        original = "UUID=AAA /srv/data apfs rw,noatime 0 2"
        owned = [{"volume_uuid": "AAA", "mount_point": "/srv/data", "fs_type": "apfs", "options": "ro"}]
        frozen, originals = mg._rewrite_owned_fstab(
            "UUID=OTHER /other apfs rw\n" + original + "\n", owned,
        )
        fstab.write_text(frozen, encoding="utf-8")
        self.assertEqual(originals["/srv/data"], original)
        result = mg.restore_fstab_host(str(fstab), owned, created_by_mega2=False,
                                      original_lines=originals)
        self.assertEqual(result["removed_entries"], ["UUID=AAA /srv/data apfs ro,noatime 0 2"])
        written = fstab.read_text(encoding="utf-8")
        self.assertIn(original, written)
        self.assertIn("UUID=OTHER /other apfs rw", written)
        self.assertNotIn("UUID=AAA /srv/data apfs ro,noatime 0 2", written)

    def test_dl51_unfreeze_cli_stays_closed(self):
        self.assertFalse(mg.MIGRATE_UNFREEZE_CLI_OPEN)
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(mg.migrate_cli(["unfreeze"], out=out, err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_UNFREEZE_NOT_YET_ENABLED")
        self.assertFalse(mg.migrate_gate_state()["migrate unfreeze"])

    def test_dl51_class_b_record_requires_a_valid_null_grant_manifest(self):
        root = self.make_root(challenge_state="cutover-frozen")
        document = freeze_document()
        document["stage"] = "freezing_failed"
        document["deployment_id"] = "dep-0001"
        document["generation"] = 3
        document["authority_root"] = str(root)
        mg.write_pre_freeze_state(root, document)
        self.assertTrue(mg.unfreeze_authority(root / "deployment-manifest.json", str(root))["allowed"])
        granted = self.make_root(challenge_state="cutover-frozen", active_grant={"grant_tx_id": "g-1"})
        document = freeze_document()
        document["stage"] = "freezing_failed"
        mg.write_pre_freeze_state(granted, document)
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.unfreeze_authority(granted / "deployment-manifest.json", str(granted))
        self.assertEqual(ctx.exception.code, "AUTHORITY_STATE_BLOCKED")
        empty = self.make_root(challenge_state="cutover-frozen", active_grant={})
        document = freeze_document()
        document["stage"] = "freezing_failed"
        mg.write_pre_freeze_state(empty, document)
        with self.assertRaises(mg.MigrateError) as empty_ctx:
            mg.unfreeze_authority(empty / "deployment-manifest.json", str(empty))
        self.assertEqual(empty_ctx.exception.code, "AUTHORITY_STATE_BLOCKED")
        corrupt = self.make_root(challenge_state="cutover-frozen", generation=-1)
        document = freeze_document()
        document["stage"] = "freezing_failed"
        mg.write_pre_freeze_state(corrupt, document)
        with self.assertRaises(mg.MigrateError) as corrupt_ctx:
            mg.unfreeze_authority(corrupt / "deployment-manifest.json", str(corrupt))
        self.assertIn(corrupt_ctx.exception.code, ("MANIFEST_CORRUPT", "AUTHORITY_STATE_BLOCKED"))
        missing = self.make_root()
        (missing / "deployment-manifest.json").unlink()
        with self.assertRaises(mg.MigrateError) as missing_ctx:
            mg.unfreeze_authority(missing / "deployment-manifest.json", str(missing))
        self.assertIn(missing_ctx.exception.code, ("MANIFEST_CORRUPT", "AUTHORITY_STATE_BLOCKED"))
        truncated = self.make_root(challenge_state="migrated-out", active_grant={"grant_tx_id": "g-1"})
        document = freeze_document()
        document["stage"] = "freezing_failed"
        mg.write_pre_freeze_state(truncated, document)
        manifest_path = truncated / "deployment-manifest.json"
        manifest_path.write_bytes(manifest_path.read_bytes()[:-5])
        with self.assertRaises(mg.MigrateError) as truncated_ctx:
            mg.unfreeze_authority(manifest_path, str(truncated))
        self.assertIn(truncated_ctx.exception.code, ("MANIFEST_CORRUPT", "AUTHORITY_STATE_BLOCKED"))
        foreign = self.make_root(challenge_state="freezing_failed", authority_root="/different")
        with self.assertRaises(mg.MigrateError) as foreign_ctx:
            mg.unfreeze_authority(foreign / "deployment-manifest.json", str(foreign))
        self.assertEqual(foreign_ctx.exception.code, "AUTHORITY_STATE_BLOCKED")
        stale = self.make_root(challenge_state="cutover-frozen", deployment_id="dep-other")
        document = freeze_document()
        document["stage"] = "freezing_failed"
        document["deployment_id"] = "dep-0001"
        document["generation"] = 3
        mg.write_pre_freeze_state(stale, document)
        with self.assertRaises(mg.MigrateError) as stale_ctx:
            mg.unfreeze_authority(stale / "deployment-manifest.json", str(stale))
        self.assertEqual(stale_ctx.exception.code, "AUTHORITY_STATE_BLOCKED")
        migrated = self.make_root(challenge_state="migrated-out")
        document = freeze_document()
        document["stage"] = "freezing_failed"
        document["deployment_id"] = "dep-0001"
        mg.write_pre_freeze_state(migrated, document)
        with self.assertRaises(mg.MigrateError) as migrated_ctx:
            mg.unfreeze_authority(migrated / "deployment-manifest.json", str(migrated))
        self.assertEqual(migrated_ctx.exception.code, "AUTHORITY_STATE_BLOCKED")

    def test_dl51_lvm_refuses_ambiguous_tokens_and_omits_debug_flag(self):
        host = FakeHost(answers=[
            ("lvs", (0, "lv-uuid-1 -ri-a----- other\n", "")),
            ("blockdev", (0, "1\n", "")),
        ])
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.lvm_state_read("/dev/vg0/data", host=host)
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        split = FakeHost(answers=[
            ("lvs", (0, "lv-uuid-1 -ri-a-----\n", "")),
            ("blockdev", (0, "0 1\n", "")),
        ])
        with self.assertRaises(mg.MigrateError) as split_ctx:
            mg.lvm_state_read("/dev/vg0/data", host=split)
        self.assertEqual(split_ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        host = self.lvm_host()
        mg.unfreeze_lvm_group_rw({"lv_path": "/dev/vg0/data", "lv_uuid": "lv-uuid-1"}, host=host)
        self.assertFalse(any(" -d " in (" %s " % line) for line in host.argvs() if line.startswith("lvs")))
        stuck = self.lvm_host(attr_after="-ri-a-----", getro_after="1")
        with self.assertRaises(mg.MigrateError) as stuck_ctx:
            mg.unfreeze_lvm_group_rw({"lv_path": "/dev/vg0/data", "lv_uuid": "lv-uuid-1"}, host=stuck)
        self.assertEqual(stuck_ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")

    def test_dl51_restore_is_idempotent_and_keeps_foreign_comments(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        directory = Path(holder.name)
        owned = [{"volume_uuid": "AAA", "mount_point": "/srv/data", "fs_type": "apfs", "options": "ro"}]
        original = "UUID=AAA /srv/data apfs rw,noatime 0 2"
        frozen, originals = mg._rewrite_owned_fstab(
            "UUID=OTHER /other apfs rw\n" + original + "\n", owned,
        )
        fstab = directory / "fstab"
        fstab.write_text(frozen, encoding="utf-8")
        mg.restore_fstab_host(str(fstab), owned, original_lines=originals)
        again = mg.restore_fstab_host(str(fstab), owned, original_lines=originals)
        self.assertEqual(again["removed_entries"], [])
        self.assertIn(original, fstab.read_text(encoding="utf-8"))
        commented = directory / "fstab-comment"
        commented.write_text(
            "#\n# Warning - this file should only be modified with vifs(8)\n#\n"
            "# operator note\n"
            "UUID=AAA /srv/data apfs ro\n",
            encoding="utf-8",
        )
        kept = mg.restore_fstab_host(str(commented), owned, created_by_mega2=True)
        self.assertFalse(kept["removed"])
        self.assertTrue(commented.exists())
        self.assertIn("# operator note", commented.read_text(encoding="utf-8"))
        bare = directory / "fstab-bare"
        bare.write_bytes(b"UUID=OTHER /other apfs ro\nUUID=AAA /srv/data apfs ro")
        mg.restore_fstab_host(str(bare), owned, created_by_mega2=False)
        self.assertEqual(bare.read_bytes(), b"UUID=OTHER /other apfs ro\n")
        typed = directory / "fstab-type"
        typed_owned = [{"volume_uuid": "AAA", "mount_point": "/srv/data", "options": "ro"}]
        typed_frozen, typed_originals = mg._rewrite_owned_fstab(
            "UUID=AAA /srv/data apfs rw 0 2\n", typed_owned,
        )
        typed.write_text(typed_frozen, encoding="utf-8")
        mg.restore_fstab_host(str(typed), typed_owned, original_lines=typed_originals)
        self.assertIn("UUID=AAA /srv/data apfs rw 0 2", typed.read_text(encoding="utf-8"))

    def test_dl51_stage1_original_round_trip_keeps_a_trailing_slash_mount(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        fstab = Path(holder.name) / "fstab"
        original = "UUID=AAA /srv/data/ apfs rw 0 2"
        owned = [{"volume_uuid": "AAA", "mount_point": "/srv/data/", "fs_type": "apfs", "options": "ro"}]
        rewritten, originals = mg._rewrite_owned_fstab(original + "\n", owned)
        fstab.write_text(rewritten, encoding="utf-8")
        mg.restore_fstab_host(str(fstab), owned, original_lines=originals)
        self.assertEqual(fstab.read_text(encoding="utf-8"), original + "\n")

    def test_dl51_restore_refuses_a_running_vifs_and_holds_the_published_inode(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        fstab = Path(holder.name) / "fstab"
        fstab.write_text("UUID=OTHER /other apfs rw\nUUID=AAA /srv/data apfs ro\n", encoding="utf-8")
        owned = [{"volume_uuid": "AAA", "mount_point": "/srv/data", "fs_type": "apfs", "options": "ro"}]
        busy = FakeHost(answers=[
            ("ps -axo comm=", (0, "vifs\n", "")),
            ("pgrep -x vifs", (0, "42\n", "")),
        ])
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.restore_fstab_host(str(fstab), owned, host=busy)
        self.assertEqual(ctx.exception.code, "FSTAB_LOCK_BUSY")
        self.assertIn("UUID=AAA /srv/data apfs ro", fstab.read_text(encoding="utf-8"))
        seen = []
        real_replace = os.replace

        def probe(src, dst):
            real_replace(src, dst)
            child = subprocess.run(
                [sys.executable, "-c",
                 "import fcntl, os, sys\n"
                 "fd = os.open(sys.argv[1], os.O_RDWR)\n"
                 "try:\n"
                 "    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
                 "    print('unlocked')\n"
                 "except BlockingIOError:\n"
                 "    print('locked')\n"
                 "finally:\n"
                 "    os.close(fd)\n",
                 dst],
                capture_output=True, text=True, check=False,
            )
            seen.append(child.stdout.strip() or child.stderr.strip() or "error")

        with mock.patch.object(mg.os, "replace", side_effect=probe):
            mg.restore_fstab_host(str(fstab), owned)
        self.assertEqual(seen, ["locked"])

    def test_dl51_restore_refuses_edited_duplicate_and_symlink_entries(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        directory = Path(holder.name)
        owned = [{"volume_uuid": "AAA", "mount_point": "/srv/data", "fs_type": "apfs", "options": "ro"}]
        edited = directory / "fstab-edited"
        edited.write_text("UUID=AAA /srv/data apfs rw,noatime 0 2\n", encoding="utf-8")
        before = edited.read_bytes()
        with self.assertRaises(mg.MigrateError) as edited_ctx:
            mg.restore_fstab_host(str(edited), owned, created_by_mega2=False)
        self.assertEqual(edited_ctx.exception.code, "FSTAB_ENTRY_CONFLICT")
        self.assertEqual(edited.read_bytes(), before)
        duplicated = directory / "fstab-dup"
        duplicated.write_text(
            "UUID=AAA /srv/data apfs ro\nUUID=AAA /srv/data apfs ro\n",
            encoding="utf-8",
        )
        with self.assertRaises(mg.MigrateError) as dup_ctx:
            mg.restore_fstab_host(str(duplicated), owned, created_by_mega2=False)
        self.assertEqual(dup_ctx.exception.code, "FSTAB_ENTRY_CONFLICT")
        target = directory / "real-fstab"
        target.write_text("UUID=AAA /srv/data apfs ro\n", encoding="utf-8")
        linked = directory / "fstab-link"
        os.symlink(str(target), str(linked))
        with self.assertRaises(mg.MigrateError) as link_ctx:
            mg.restore_fstab_host(str(linked), owned, created_by_mega2=False)
        self.assertEqual(link_ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertIn("is not a regular fstab file", link_ctx.exception.message)
        self.assertEqual(target.read_text(encoding="utf-8"), "UUID=AAA /srv/data apfs ro\n")

    def test_dl51_lvm_refuses_a_post_switch_uuid_change_and_multi_row_output(self):
        calls = {"n": 0}

        def lvs_output(argv):
            calls["n"] += 1
            uuid = "lv-uuid-1" if calls["n"] == 1 else "lv-uuid-2"
            attr = "-ri-a-----" if calls["n"] == 1 else "-wi-a-----"
            return (0, "  %s %s\n" % (uuid, attr), "")

        host = FakeHost(answers=[
            ("lvchange", (0, "", "")),
            ("lvs", lvs_output),
            ("blockdev", lambda argv: (0, "1\n", "") if calls["n"] == 1 else (0, "0\n", "")),
        ])
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.unfreeze_lvm_group_rw({"lv_path": "/dev/vg0/data", "lv_uuid": "lv-uuid-1"}, host=host)
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        multi = FakeHost(answers=[
            ("lvs", (0, "lv-uuid-1 -ri-a-----\nlv-uuid-2 -wi-a-----\n", "")),
            ("blockdev", (0, "1\n", "")),
        ])
        with self.assertRaises(mg.MigrateError) as multi_ctx:
            mg.lvm_state_read("/dev/vg0/data", host=multi)
        self.assertEqual(multi_ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")

class MigrateCliEntryTests(unittest.TestCase):
    """GC-06: migrate helpers are reached from the real installer CLI."""

    def test_dl51_deploy_local_migrate_export_is_wired(self):
        script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        proc = subprocess.run(
            [str(script), *["migrate", "export", "--intent=cutover"]],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 78)
        self.assertIn("MIGRATE_CUTOVER_NOT_YET_ENABLED", proc.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)
        drill = subprocess.run(
            [str(script), *["migrate", "export", "--intent=drill"]],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(drill.returncode, 78)
        self.assertIn("MIGRATE_EXPORT_NOT_YET_ENABLED", drill.stderr)

    def test_dl51_deploy_local_migrate_unfreeze_is_wired(self):
        script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        proc = subprocess.run(
            [str(script), *["migrate", "unfreeze"]],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 78)
        self.assertIn("MIGRATE_UNFREEZE_NOT_YET_ENABLED", proc.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)


class MigrateUnfreezeR4Tests(TempRootMixin, unittest.TestCase):
    """DL-51 R4: barriers before Class B, the transaction binding and the full row restore."""

    def lvm_host(self, uuid="lv-uuid-1", attr_before="-ri-a-----", getro_before="1",
                 attr_after="-wi-a-----", getro_after="0", lvchange_rc=0):
        attrs = [attr_before, attr_after]

        def lvs_output(argv):
            attr = attrs.pop(0) if len(attrs) > 1 else attrs[0]
            return (0, "  %s %s\n" % (uuid, attr), "")

        block = {"getro": [getro_before, getro_after]}

        def blockdev_output(argv):
            value = block["getro"].pop(0) if len(block["getro"]) > 1 else block["getro"][0]
            return (0, value + "\n", "")

        return FakeHost(answers=[
            ("lvchange", (lvchange_rc, "", "lvchange failed" if lvchange_rc else "")),
            ("lvs", lvs_output),
            ("blockdev", blockdev_output),
        ])

    def directory(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        return Path(holder.name)

    # --- codex P1-A / claude P2-2 -------------------------------------------

    def test_dl51_barriers_run_before_any_class_b_or_common_success(self):
        for marker, code in (("pending-dir-sync", "MANIFEST_DIR_SYNC_REQUIRED"),
                             ("restore-fence-state.json", "RESIDUAL_FENCE_STATE")):
            for challenge in ("freezing_failed", "cutover-frozen"):
                root = self.make_root(challenge_state=challenge)
                manifest_path = root / "deployment-manifest.json"
                document = freeze_document()
                document["stage"] = "freezing_failed"
                document["deployment_id"] = "dep-0001"
                document["generation"] = 3
                document["authority_root"] = str(root)
                mg.write_pre_freeze_state(root, document)
                self.assertTrue(mg.unfreeze_authority(manifest_path, str(root))["allowed"])
                barrier = (root / marker) if marker == "restore-fence-state.json" else mf.pending_sync_path(manifest_path)
                barrier.touch()
                with self.assertRaises(mg.MigrateError) as ctx:
                    mg.unfreeze_authority(manifest_path, str(root))
                self.assertEqual(ctx.exception.code, code, "%s/%s" % (marker, challenge))
                generic = mf.inspect_local_write_authority(manifest_path, "migrate_unfreeze", authority_root=str(root))
                self.assertEqual(generic["error"]["code"], code)

    # --- codex P1-B / claude P2-3 -------------------------------------------

    def test_dl51_class_b_record_is_bound_to_the_freeze_intent_and_sequence(self):
        root = self.make_root(
            challenge_state="cutover-frozen", freeze_seq=8,
            freeze_intent={"tx_id": "tx-2", "freeze_seq": 8},
        )
        document = freeze_document()
        document["stage"] = "freezing_failed"
        document["deployment_id"] = "dep-0001"
        document["generation"] = 3
        document["authority_root"] = str(root)
        mg.write_pre_freeze_state(root, document)
        manifest_path = root / "deployment-manifest.json"
        with self.assertRaises(mg.MigrateError) as stale:
            mg.unfreeze_authority(manifest_path, str(root))
        self.assertEqual(stale.exception.code, "AUTHORITY_STATE_BLOCKED")

        with self.assertRaises(mg.MigrateError) as omitted_root:
            mg.unfreeze_authority(manifest_path)
        self.assertEqual(omitted_root.exception.code, "AUTHORITY_STATE_BLOCKED")

        matching = self.make_root(
            challenge_state="cutover-frozen", freeze_seq=7,
            freeze_intent={"tx_id": "tx-1", "freeze_seq": 7},
        )
        document["authority_root"] = str(matching)
        mg.write_pre_freeze_state(matching, document)
        self.assertTrue(mg.unfreeze_authority(matching / "deployment-manifest.json", str(matching))["allowed"])

        wrong_tx = self.make_root(
            challenge_state="cutover-frozen", freeze_seq=7,
            freeze_intent={"tx_id": "tx-2", "freeze_seq": 7},
        )
        document["authority_root"] = str(wrong_tx)
        mg.write_pre_freeze_state(wrong_tx, document)
        with self.assertRaises(mg.MigrateError) as other_tx:
            mg.unfreeze_authority(wrong_tx / "deployment-manifest.json", str(wrong_tx))
        self.assertEqual(other_tx.exception.code, "AUTHORITY_STATE_BLOCKED")

        wrong_seq = self.make_root(
            challenge_state="cutover-frozen", freeze_seq=8,
            freeze_intent={"tx_id": "tx-1", "freeze_seq": 7},
        )
        document["authority_root"] = str(wrong_seq)
        mg.write_pre_freeze_state(wrong_seq, document)
        with self.assertRaises(mg.MigrateError) as sequence:
            mg.unfreeze_authority(wrong_seq / "deployment-manifest.json", str(wrong_seq))
        self.assertEqual(sequence.exception.code, "AUTHORITY_STATE_BLOCKED")

        corrupt = self.make_root(challenge_state="freezing_failed")
        mg.freeze_state_path(corrupt).write_text("{not json", encoding="utf-8")
        with self.assertRaises(mg.MigrateError) as broken:
            mg.unfreeze_authority(corrupt / "deployment-manifest.json", str(corrupt))
        self.assertEqual(broken.exception.code, "FREEZE_STATE_CORRUPT")

    def test_dl51_grant_and_project_gates_refuse(self):
        project = self.make_root(challenge_state="freezing_failed", project="other")
        document = freeze_document()
        document["stage"] = "freezing_failed"
        document["deployment_id"] = "dep-0001"
        document["generation"] = 3
        document["authority_root"] = str(project)
        mg.write_pre_freeze_state(project, document)
        with self.assertRaises(mg.MigrateError) as wrong_project:
            mg.unfreeze_authority(project / "deployment-manifest.json", str(project))
        self.assertEqual(wrong_project.exception.code, "AUTHORITY_STATE_BLOCKED")

        missing = self.make_root(challenge_state="cutover-frozen")
        manifest_path = missing / "deployment-manifest.json"
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        payload.pop("active_grant")
        manifest_path.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaises(mg.MigrateError) as unknown_grant:
            mg.unfreeze_authority(manifest_path, str(missing))
        self.assertEqual(unknown_grant.exception.code, "AUTHORITY_STATE_BLOCKED")

    # --- codex P1-C / claude P1-1 -------------------------------------------

    def test_dl51_stage1_row_round_trips_for_every_option_shape(self):
        shapes = [
            ({"volume_uuid": "AAA", "mount_point": "/srv/data", "fs_type": "ext4", "options": "ro"}, None),
            ({"volume_uuid": "AAA", "mount_point": "/srv/data", "fs_type": "ext4", "options": "defaults"}, None),
            ({"volume_uuid": "AAA", "mount_point": "/srv/data", "fs_type": "ext4", "options": "rw,noatime"}, None),
            ({"volume_uuid": "AAA", "mount_point": "/srv/data", "fs_type": "apfs", "options": "rw,nobrowse"}, None),
            ({"volume_uuid": "AAA", "mount_point": "/srv/data", "fs_type": "auto", "options": "ro"},
             "UUID=AAA /srv/data ext4 rw 0 2"),
        ]
        for index, (owned_entry, original) in enumerate(shapes):
            directory = self.directory() / str(index)
            directory.mkdir()
            owned = [owned_entry]
            source_text = (original + "\n") if original else "# existing\n"
            rewritten, originals = mg._rewrite_owned_fstab(source_text, owned)
            fstab = directory / "fstab"
            fstab.write_text(rewritten, encoding="utf-8")
            mg.restore_fstab_host(str(fstab), owned, original_lines=originals)
            restored = fstab.read_text(encoding="utf-8")
            if original:
                self.assertIn(original, restored, owned_entry)
            else:
                self.assertNotIn("/srv/data", restored, owned_entry)
            self.assertIn("# existing", restored) if not original else None

    def test_dl51_restore_refuses_edited_dump_pass_and_mixed_duplicates(self):
        directory = self.directory()
        owned = [{"volume_uuid": "AAA", "mount_point": "/srv/data", "fs_type": "apfs", "options": "ro"}]
        original = "UUID=AAA /srv/data apfs rw 0 2"
        frozen, originals = mg._rewrite_owned_fstab(original + "\n", owned)
        self.assertEqual(frozen.strip(), "UUID=AAA /srv/data apfs ro 0 2")
        edited = directory / "fstab-edited"
        edited.write_text("UUID=AAA /srv/data apfs ro 0 1\n", encoding="utf-8")
        before = edited.read_bytes()
        with self.assertRaises(mg.MigrateError) as dump:
            mg.restore_fstab_host(str(edited), owned, original_lines=originals)
        self.assertEqual(dump.exception.code, "FSTAB_ENTRY_CONFLICT")
        self.assertEqual(edited.read_bytes(), before)

        appended = directory / "fstab-appended"
        rewritten, appended_originals = mg._rewrite_owned_fstab("# existing\n", owned)
        self.assertEqual(appended_originals, {})
        appended.write_text(rewritten.replace("ro", "ro,noauto"), encoding="utf-8")
        appended_before = appended.read_bytes()
        with self.assertRaises(mg.MigrateError) as extra:
            mg.restore_fstab_host(str(appended), owned, original_lines=appended_originals)
        self.assertEqual(extra.exception.code, "FSTAB_ENTRY_CONFLICT")
        self.assertEqual(appended.read_bytes(), appended_before)

        for order in (
            "UUID=AAA /srv/data apfs rw 0 2\nUUID=AAA /srv/data apfs ro 0 2\n",
            "UUID=AAA /srv/data apfs ro 0 2\nUUID=AAA /srv/data apfs rw 0 2\n",
        ):
            duplicate = directory / "fstab-dup"
            duplicate.write_text(order, encoding="utf-8")
            before = duplicate.read_bytes()
            with self.assertRaises(mg.MigrateError) as clash:
                mg.restore_fstab_host(str(duplicate), owned, original_lines=originals)
            self.assertEqual(clash.exception.code, "FSTAB_ENTRY_CONFLICT")
            self.assertEqual(duplicate.read_bytes(), before)

    def test_dl51_restore_refuses_a_missing_host_fstab_or_missing_owned_row(self):
        directory = self.directory()
        owned = [{"volume_uuid": "AAA", "mount_point": "/srv/data", "fs_type": "apfs", "options": "ro"}]
        original = "UUID=AAA /srv/data apfs rw 0 2"
        with self.assertRaises(mg.MigrateError) as missing_file:
            mg.restore_fstab_host(str(directory / "absent"),
                                  owned, original_lines={"/srv/data": original})
        self.assertEqual(missing_file.exception.code, "FSTAB_ENTRY_CONFLICT")

        removed = directory / "fstab-removed"
        removed.write_text("UUID=OTHER /other apfs rw\n", encoding="utf-8")
        before = removed.read_bytes()
        with self.assertRaises(mg.MigrateError) as missing_row:
            mg.restore_fstab_host(str(removed), owned, original_lines={"/srv/data": original})
        self.assertEqual(missing_row.exception.code, "FSTAB_ENTRY_CONFLICT")
        self.assertEqual(removed.read_bytes(), before)

        commented = directory / "fstab-commented"
        commented.write_text(
            "UUID=OTHER /other apfs rw\n# UUID=AAA /srv/data apfs ro 0 2\n", encoding="utf-8",
        )
        with self.assertRaises(mg.MigrateError) as commented_out:
            mg.restore_fstab_host(str(commented), owned, original_lines={"/srv/data": original})
        self.assertEqual(commented_out.exception.code, "FSTAB_ENTRY_CONFLICT")

    def test_dl51_restore_refuses_collisions_duplicates_type_and_column_conflicts(self):
        directory = self.directory()
        owned = [{"volume_uuid": "AAA", "mount_point": "/srv/data", "fs_type": "apfs", "options": "ro"}]
        colliding = {"/srv/data": "UUID=AAA /srv/data apfs rw 0 2",
                     "/srv/data/": "UUID=AAA /srv/data apfs rw 0 3"}
        fstab = directory / "fstab"
        fstab.write_text("UUID=AAA /srv/data apfs ro 0 2\n", encoding="utf-8")
        with self.assertRaises(mg.MigrateError) as clash:
            mg.restore_fstab_host(str(fstab), owned, original_lines=colliding)
        self.assertEqual(clash.exception.code, "FSTAB_ENTRY_CONFLICT")

        duplicated = [
            {"volume_uuid": "AAA", "mount_point": "/srv/data", "fs_type": "apfs", "options": "ro"},
            {"volume_uuid": "AAA", "mount_point": "/srv/data/", "fs_type": "apfs", "options": "ro"},
        ]
        with self.assertRaises(mg.MigrateError) as duplicate:
            mg.restore_fstab_host(str(fstab), duplicated)
        self.assertEqual(duplicate.exception.code, "FSTAB_ENTRY_CONFLICT")

        typed = directory / "fstab-type"
        typed.write_text("UUID=AAA /srv/data ext4 ro\n", encoding="utf-8")
        with self.assertRaises(mg.MigrateError) as wrong_type:
            mg.restore_fstab_host(str(typed), owned)
        self.assertEqual(wrong_type.exception.code, "FSTAB_ENTRY_CONFLICT")

        for line in ("UUID=AAA /srv/data apfs\n", "UUID=AAA /srv/data apfs ro 0 2 extra 9\n"):
            columns = directory / "fstab-columns"
            columns.write_text(line, encoding="utf-8")
            with self.assertRaises(mg.MigrateError) as shape:
                mg.restore_fstab_host(str(columns), owned)
            self.assertEqual(shape.exception.code, "STORAGE_FENCE_UNPROVABLE")

    def test_dl51_restore_keeps_crlf_mode_created_flag_and_cleans_the_temp(self):
        directory = self.directory()
        owned = [{"volume_uuid": "AAA", "mount_point": "/srv/data", "fs_type": "apfs", "options": "ro"}]
        original = "UUID=AAA /srv/data apfs rw 0 2"
        frozen, originals = mg._rewrite_owned_fstab(original + "\n", owned)
        crlf = directory / "fstab-crlf"
        crlf.write_bytes(
            b"UUID=OTHER /other apfs rw\r\n" + frozen.replace("\n", "\r\n").encode("utf-8"),
        )
        os.chmod(crlf, 0o640)
        mg.restore_fstab_host(str(crlf), owned, original_lines=originals)
        raw = crlf.read_bytes()
        self.assertIn(b"UUID=AAA /srv/data apfs rw 0 2\r\n", raw)
        self.assertEqual(stat.S_IMODE(os.stat(crlf).st_mode), 0o640)
        self.assertEqual([p.name for p in directory.iterdir() if p.name.endswith(".tmp")], [])

        only_owned = directory / "fstab-own"
        only_owned.write_text("#\n# Warning - this file should only be modified with vifs(8)\n#\n"
                              "UUID=AAA /srv/data apfs ro\n", encoding="utf-8")
        kept = mg.restore_fstab_host(str(only_owned), owned, created_by_mega2=False)
        self.assertFalse(kept["removed"])
        self.assertTrue(only_owned.exists())
        self.assertNotIn("UUID=AAA /srv/data apfs ro", only_owned.read_text(encoding="utf-8"))
        self.assertIn("Warning - this file should only be modified", only_owned.read_text(encoding="utf-8"))

        failing = directory / "fstab-fail"
        failing.write_text("UUID=OTHER /other apfs rw\nUUID=AAA /srv/data apfs ro\n", encoding="utf-8")
        with mock.patch.object(mg.os, "write", side_effect=OSError(5, "I/O error")):
            with self.assertRaises(OSError):
                mg.restore_fstab_host(str(failing), owned)
        self.assertEqual([p.name for p in directory.iterdir() if p.name.endswith(".tmp")], [])

    def test_dl51_restore_revalidates_the_locked_inode_before_replace(self):
        directory = self.directory()
        owned = [{"volume_uuid": "AAA", "mount_point": "/srv/data", "fs_type": "apfs", "options": "ro"}]
        fstab = directory / "fstab"
        fstab.write_text("UUID=OTHER /other apfs rw\nUUID=AAA /srv/data apfs ro\n", encoding="utf-8")
        real_write = os.write
        swapped = []

        def swapping_write(fd, data):
            written = real_write(fd, data)
            if not swapped:
                swapped.append(1)
                replacement = directory / "replacement"
                replacement.write_text("UUID=EVIL /srv/data apfs rw\n", encoding="utf-8")
                os.replace(str(replacement), str(fstab))
            return written

        with mock.patch.object(mg.os, "write", side_effect=swapping_write):
            with self.assertRaises(mg.MigrateError) as changed:
                mg.restore_fstab_host(str(fstab), owned)
        self.assertEqual(changed.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertEqual(fstab.read_text(encoding="utf-8"), "UUID=EVIL /srv/data apfs rw\n")

    # --- claude P2-5 --------------------------------------------------------

    def test_dl51_lvm_refuses_every_nonzero_host_status(self):
        for needle in ("lvs", "blockdev"):
            answers = [("lvchange", (0, "", "")), ("lvs", (0, "  lv-uuid-1 -ri-a-----\n", "")),
                       ("blockdev", (0, "1\n", ""))]
            answers = [
                (name, (1, result[1], "%s failed" % name) if name == needle else result)
                for name, result in answers
            ]
            with self.assertRaises(mg.MigrateError) as ctx:
                mg.lvm_state_read("/dev/vg0/data", host=FakeHost(answers=answers))
            self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE", needle)
        with self.assertRaises(mg.MigrateError) as switch:
            mg.unfreeze_lvm_group_rw(
                {"lv_path": "/dev/vg0/data", "lv_uuid": "lv-uuid-1"},
                host=self.lvm_host(lvchange_rc=1),
            )
        self.assertEqual(switch.exception.code, "STORAGE_FENCE_UNPROVABLE")

    def test_dl51_cli_intents_use_the_intent_specific_gate_codes(self):
        script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        for intent, code in (("cutover", "MIGRATE_CUTOVER_NOT_YET_ENABLED"),
                             ("drill", "MIGRATE_EXPORT_NOT_YET_ENABLED")):
            proc = subprocess.run(
                [str(script), "migrate", "export", "--intent=%s" % intent],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 78)
            self.assertIn(code, proc.stderr)
