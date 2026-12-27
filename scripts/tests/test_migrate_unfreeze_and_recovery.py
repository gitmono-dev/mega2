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


def container_doc(name, image_id="sha256:aaa", running=True, policy="unless-stopped"):
    return {
        "Name": "/" + name,
        "Id": "cid-" + name,
        "Image": image_id,
        "Config": {"Image": "mega2:" + name},
        "State": {
            "Status": "running" if running else "exited",
            "Running": running,
            "ExitCode": 0,
            "StartedAt": "2026-12-17T00:00:00Z",
        },
        "HostConfig": {"RestartPolicy": {"Name": policy}},
        "RestartCount": 0,
    }


class FakePg:
    """Answers by SQL substring, passing the bound parameters to callables."""

    def __init__(self, answers=None, default=()):
        self.answers = list(answers or [])
        self.default = list(default)
        self.queries = []
        self.executed = []

    def _guard(self, sql, params):
        text = " ".join(str(sql).split())
        if " IN (" in text and " IN (SELECT " not in text:
            raise AssertionError("SQL must bind lists with ANY(%s), not IN (...): " + str(sql))
        if any(isinstance(item, (list, tuple)) for item in params) and "ANY(%s)" not in text:
            raise AssertionError("list parameters require ANY(%s): " + str(sql))
        if "ANY(%s)" in text and not any(isinstance(item, (list, tuple)) for item in params):
            raise AssertionError("ANY(%s) requires a bound list parameter: " + str(sql))
        if "pg_terminate_backend" in text and "pid <> pg_backend_pid()" not in text:
            raise AssertionError("drain must exclude pg_backend_pid(): " + str(sql))

    def _rows(self, sql, params):
        self._guard(sql, params)
        for needle, rows in self.answers:
            if needle in sql:
                return list(rows(sql, params) if callable(rows) else rows)
        return list(self.default)

    def query(self, sql, params=()):
        bound = tuple(params)
        self.queries.append((sql, bound))
        return self._rows(sql, bound)

    def execute(self, sql, params=()):
        bound = tuple(params)
        self._guard(sql, bound)
        self.executed.append(sql)
        return 1

    def statements(self):
        return [sql for sql, _params in self.queries]


def standard_answers(
    *,
    rolsuper=False,
    rolcreaterole=True,
    signal_backend=True,
    control_direct=True,
    schema_create=True,
    unrelated_shared=False,
    unrelated_readable=True,
    role_connect=True,
    managed_datacl=None,
    settings_rows=None,
    gucs_rows=None,
    prepared_xacts=0,
    failed_sql=None,
):
    """The standard migration preflight catalog answers, tunable per test."""
    control_datacl = (
        ["%s=c/postgres" % role for role in CONTROL_ROLES]
        if control_direct
        else ["=Tc/postgres"]
    )

    def database_row(sql, params):
        name = params[0]
        return [{"datname": name, "datacl": managed_datacl, "datconnlimit": -1}]

    def control_row(sql, params):
        roles, databases = params[0], params[1]
        rows = []
        for role in roles:
            for db in databases:
                rows.append({
                    "role": role,
                    "db": db,
                    "ok": role_connect and control_direct,
                    "datacl": control_datacl,
                })
        return rows

    def role_connect_row(sql, params):
        db, roles = params[0], params[1]
        return [{"role": role, "ok": role_connect} for role in roles]

    def unrelated_row(sql, params):
        if not unrelated_readable:
            raise RuntimeError("catalog read-back failed")
        datacl = ["%s=c/postgres" % MANAGED_ROLES[0]] if unrelated_shared else None
        return [{"datname": params[0], "datacl": datacl}]

    answers = [
        ("FROM pg_roles WHERE rolname = %s", [{
            "rolname": "mega2_export",
            "rolsuper": rolsuper,
            "rolcreaterole": rolcreaterole,
            "rolbypassrls": False,
        }]),
        ("pg_signal_backend", [{"ok": signal_backend}]),
        ("has_database_privilege(r.rolname, d.datname, 'CONNECT')", control_row),
        ("has_database_privilege(r.rolname, %s, 'CONNECT') AS ok ", role_connect_row),
        ("has_schema_privilege", [{"ok": schema_create, "db": "mega2"}]),
        ("datconnlimit", database_row),
        ("FROM pg_db_role_setting", settings_rows if settings_rows is not None else []),
        ("FROM pg_settings", gucs_rows if gucs_rows is not None else []),
        ("FROM pg_stat_activity", []),
        ("pg_auth_members", []),
        ("FROM pg_shdepend", [{"shared": 0}]),
        ("SELECT datname, datacl FROM pg_database WHERE datname = %s", unrelated_row),
        ("FROM pg_prepared_xacts", [{"pending": prepared_xacts}]),
    ]
    if failed_sql:
        answers.insert(0, (failed_sql, None))
    return answers


def freeze_inputs(**overrides):
    inputs = {
        "project": "mega2",
        "deployment_id": "dep-0001",
        "generation": 3,
        "freeze_seq": 7,
        "services": [{
            "service": "mega2",
            "existed": True,
            "cid": "cid-mega2",
            "image_ref": "mega2:latest",
            "image_id": "sha256:aaa",
            "repo_digests": ["mega2@sha256:aaa"],
            "rollback_tag": "mega2-rollback-migrate/tx-1/mega2",
            "rendered_compose_sha256": "0" * 64,
            "was_running": True,
            "restart_policy": "unless-stopped",
            "max_retry_count": 0,
        }],
        "mount_groups": {"mp": ["data"]},
        "binds": [{"mount": "mp", "src_path": "mp/data"}],
        "ports": {"mega2": 9000},
        "redis": {"appendonly": "yes"},
        "rustfs": {"volumes": ["rustfs-data"]},
        "storage_paths": ["mp/data"],
    }
    inputs.update(overrides)
    return inputs


def preflight_kwargs(root, **overrides):
    kwargs = {
        "manifest_path": Path(root) / "deployment-manifest.json",
        "authority_root": str(root),
        "pg": None,
        "managed_dbs": list(MANAGED_DBS),
        "managed_roles": list(MANAGED_ROLES),
        "control_roles": list(CONTROL_ROLES),
        "apply_order": ["mega2", "views"],
        "maintenance_db": "postgres",
        "export_role": "mega2_export",
        "unrelated_db": UNRELATED_DB,
        "schema": "mega2",
        "business_dsn_role": "mega2_app",
        "freeze_inputs": freeze_inputs(),
    }
    kwargs.update(overrides)
    return kwargs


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


class VfsFlag:
    """A statvfs-like answer with one `f_flag` value."""

    def __init__(self, flag):
        self.f_flag = flag


class FakeDocker:
    """Records every argv; container state follows update/stop/start/tag."""

    def __init__(self, containers=None, images=None, missing_images=(), compose_up_ok=True):
        self.containers = {name: json.loads(json.dumps(doc)) for name, doc in (containers or {}).items()}
        self.images = set(images or ())
        self.missing_images = set(missing_images)
        self.tags = {}
        self.calls = []
        self.started = []
        self.running_services = set()
        self.compose_up_ok = compose_up_ok
        self.volumes = {}
        self.run_stdout = ""

    def run(self, argv):
        argv = [str(part) for part in argv]
        self.calls.append(argv)
        command = argv[0]
        if command == "inspect" and len(argv) == 2:
            target = argv[1]
            if target in self.containers:
                return 0, json.dumps([self.containers[target]]), ""
            for doc in self.containers.values():
                if str(doc.get("Id") or "") == target:
                    return 0, json.dumps([doc]), ""
            return 1, "", "no such container: %s" % target
        if command == "tag":
            self.tags[argv[2]] = argv[1]
            return 0, "", ""
        if command == "update":
            name = argv[-1]
            policy = argv[1].split("=", 1)[1]
            self.containers[name]["HostConfig"]["RestartPolicy"]["Name"] = policy
            return 0, "", ""
        if command == "stop":
            name = argv[-1]
            state = self.containers[name]["State"]
            state["Running"] = False
            state["Status"] = "exited"
            return 0, "", ""
        if command == "start":
            name = argv[-1]
            state = self.containers[name]["State"]
            state["Running"] = True
            state["Status"] = "running"
            self.started.append(name)
            return 0, "", ""
        if command == "image" and argv[1] == "inspect":
            ref = argv[2]
            if ref in self.missing_images:
                return 1, "", "no such image"
            if ref in self.images or ref in self.tags:
                return 0, "[]", ""
            return 1, "", "no such image"
        if command == "image" and argv[1] == "rm":
            self.tags.pop(argv[2], None)
            return 0, "", ""
        if command == "compose":
            if "up" in argv:
                if not self.compose_up_ok:
                    return 1, "", "compose up failed"
                names = [token for token in argv[argv.index("up") + 1:] if not token.startswith("-")]
                index = 0
                while index < len(names):
                    if names[index] == "never":
                        del names[index]
                        continue
                    index += 1
                self.running_services.update(names)
            if "ps" in argv:
                return 0, "\n".join(sorted(self.running_services)), ""
            return 0, "", ""
        if command == "run":
            return 0, self.run_stdout, ""
        if command in ("rm", "exec", "volume", "ps"):
            return 0, "", ""
        return 1, "", "unsupported command: %s" % command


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
        fstab.write_text("UUID=OTHER /other apfs rw\nUUID=AAA /srv/data apfs ro\n", encoding="utf-8")
        owned = [{"volume_uuid": "AAA", "mount_point": "/srv/data", "fs_type": "apfs", "options": "ro"}]
        result = mg.restore_fstab_host(str(fstab), owned, created_by_mega2=False,
                                      original_lines={"/srv/data": original})
        self.assertEqual(result["removed_entries"], ["UUID=AAA /srv/data apfs ro"])
        written = fstab.read_text(encoding="utf-8")
        self.assertIn(original, written)
        self.assertIn("UUID=OTHER /other apfs rw", written)
        self.assertNotIn("UUID=AAA /srv/data apfs ro", written)

    def test_dl51_unfreeze_cli_stays_closed(self):
        with mock.patch.object(mg, "MIGRATE_UNFREEZE_CLI_OPEN", False):
            self.assertFalse(mg.MIGRATE_UNFREEZE_CLI_OPEN)
            out, err = io.StringIO(), io.StringIO()
            self.assertEqual(mg.migrate_cli(["unfreeze"], out=out, err=err), 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_UNFREEZE_NOT_YET_ENABLED")
            self.assertFalse(mg.migrate_gate_state()["migrate unfreeze"])

    def test_dl51_fake_host_refuses_an_unanswered_command(self):
        host = FakeHost()
        rc, _out, err = host.run(["uname", "-s"])
        self.assertEqual(rc, 1)
        self.assertIn("unsupported host command", err)
        pg = FakePg()
        with self.assertRaises(AssertionError):
            pg.query("SELECT 1 FROM pg_database WHERE datname IN (%s)", (["mega2"],))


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
        self.assertEqual(proc.returncode, 2)
        self.assertIn("MIGRATE_DRIVERS_REQUIRED", proc.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)
