"""DL-50: Stage 1+2 persistent delivery, Class B freezing_failed and Stage 3 storage_fence_verified."""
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


class FreezeStagesTests(TempRootMixin, unittest.TestCase):
    """DL-50: Stage 1+2 persistent delivery, Class B failure and Stage 3."""

    def make_layers(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        root = Path(holder.name)
        layers = [str(root / layer.lstrip("/")) for layer in pp.PERSISTENT_SYSTEMD_LAYERS]
        runs = [str(root / layer.lstrip("/")) for layer in pp.RUN_SYSTEMD_LAYERS]
        return root, layers, runs

    def freeze_document(self):
        manifest = {
            "external_pg": {
                "lock_state": {
                    "apply_order": ["mega2"],
                    "lock_phase": "unmodified",
                    "maintenance_db": "postgres",
                    "databases": {"mega2": {"orig_managed_db_acl": None, "orig_managed_db_settings": []}},
                },
            },
            "mount_groups": {},
            "binds": [],
            "ports": {},
        }
        services = {"mega2": mg.absent_service_tuple("mega2")}
        return mg.build_pre_freeze_state(
            tx_id="tx-1", project="mega2", freeze_seq=7, services=services, freeze_manifest=manifest,
        )

    def test_dl50_persistent_mount_evaluation_excludes_run_and_merges_six_layers(self):
        root, layers, runs = self.make_layers()
        etc = Path(layers[1]) / "srv-data.mount.d"
        etc.mkdir(parents=True)
        (etc / "10-first.conf").write_text("[Mount]\nOptions=rw,noatime\n", encoding="utf-8")
        (etc / "20-second.conf").write_text("[Mount]\nOptions=ro\n", encoding="utf-8")
        usr = Path(layers[4]) / "srv-data.mount.d"
        usr.mkdir(parents=True)
        (usr / "15-masked.conf").write_text("[Mount]\nOptions=rw\n", encoding="utf-8")
        (usr / "10-first.conf").write_text("[Mount]\nOptions=rw\n", encoding="utf-8")
        run_dir = Path(runs[0]) / "srv-data.mount.d"
        run_dir.mkdir(parents=True)
        (run_dir / "30-volatile.conf").write_text("[Mount]\nOptions=rw\n", encoding="utf-8")
        self.assertEqual(len(pp.PERSISTENT_SYSTEMD_LAYERS), 6)
        self.assertEqual(len(layers), 6)
        result = pp.evaluate_persistent_systemd_mount(
            "/srv/data", "srv-data.mount",
            fstab_entry={"What": "/dev/sdb1", "Where": "/srv/data", "Type": "ext4", "Options": "rw"},
            layers=layers, extra_roots=runs,
        )
        self.assertEqual(result["persistent_options"], "ro")
        self.assertEqual(result["persistent_where"], "/srv/data")
        matched = result["matched_dropins"]
        self.assertEqual(len(matched), 3)
        self.assertIn(str(etc / "10-first.conf"), matched)
        self.assertNotIn(str(usr / "10-first.conf"), matched)
        self.assertTrue(all(not path.startswith("/run/") for path in matched))
        self.assertIn(str(run_dir / "30-volatile.conf"), result["volatile_dropins"])
        proof = mg.persistent_mount_ro_proof(
            "/srv/data", "srv-data.mount",
            fstab_entry={"What": "/dev/sdb1", "Where": "/srv/data", "Type": "ext4", "Options": "rw"},
            layers=layers, extra_roots=runs,
        )
        self.assertEqual(proof["persistent_options"], "ro")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.persistent_mount_ro_proof(
                "/srv/other", "srv-data.mount",
                fstab_entry={"What": "/dev/sdb1", "Where": "/srv/data", "Type": "ext4", "Options": "rw"},
                layers=layers, extra_roots=runs,
            )
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")

    def test_dl50_dropin_paths_must_equal_the_persistent_evaluation(self):
        matched = ["/etc/systemd/system/srv-data.mount.d/10-first.conf",
                   "/etc/systemd/system/srv-data.mount.d/20-second.conf"]
        host = FakeHost(answers=[(
            "systemctl show -p DropInPaths",
            (0, "DropInPaths=%s %s /run/systemd/system/srv-data.mount.d/30-volatile.conf\n" % (matched[0], matched[1]), ""),
        )])
        reader = lambda path: "[Unit]\nDescription=harmless\n"
        proof = mg.reconcile_systemd_dropins(host, "srv-data.mount", matched, reader=reader)
        self.assertEqual(proof["persistent"], sorted(matched))
        self.assertEqual(proof["volatile"], ["/run/systemd/system/srv-data.mount.d/30-volatile.conf"])
        short = FakeHost(answers=[("systemctl show -p DropInPaths", (0, "DropInPaths=%s\n" % matched[0], ""))])
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.reconcile_systemd_dropins(short, "srv-data.mount", matched, reader=reader)
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        volatile_reader = lambda path: "[Mount]\nOptions=rw\n"
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.reconcile_systemd_dropins(host, "srv-data.mount", matched, reader=volatile_reader)
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")

    def test_dl50_darwin_fstab_single_commit_is_locked_validated_and_released(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        directory = Path(holder.name)
        fstab = directory / "fstab"
        fstab.write_text("UUID=OTHER /other apfs rw\n", encoding="utf-8")
        victim = directory / "victim"
        victim.write_text("do-not-touch\n", encoding="utf-8")
        planted = directory / "fstab.tmp"
        os.symlink(str(victim), str(planted))
        handle = mg.acquire_darwin_fstab_lock(str(fstab))
        owned = [{"volume_uuid": "AAA", "mount_point": "/srv/data", "fs_type": "apfs", "options": "ro"}]
        text = mg.render_fstab(owned, ["UUID=OTHER /other apfs rw"])
        committed = mg.commit_fstab_once(str(fstab), text, existed_before=True, created_by_mega2=False,
                                        lock_handle=handle)
        self.assertEqual(committed["operation"], "replace")
        validated = mg.validate_committed_darwin_fstab(committed, owned)
        self.assertTrue(validated["validated"])
        self.assertEqual(validated["fullfsync"], 2)
        self.assertIsNone(committed["fd"])
        written = fstab.read_text(encoding="utf-8")
        self.assertIn("UUID=OTHER /other apfs rw", written)
        self.assertIn("UUID=AAA /srv/data apfs ro", written)
        self.assertEqual(victim.read_text(encoding="utf-8"), "do-not-touch\n")
        self.assertTrue(planted.is_symlink())
        self.assertEqual(
            [path.name for path in directory.iterdir() if path.name.endswith(".tmp") and path.name != "fstab.tmp"],
            [],
        )
        mg.release_darwin_fstab_lock(handle)
        fresh = directory / "fstab-new"
        created = mg.commit_fstab_once(str(fresh), mg.render_fstab(
            [{"source": "/dev/sdb1", "mount_point": "/srv/data", "fs_type": "ext4", "options": "ro"}],
            created_by_mega2=True,
        ), existed_before=False, created_by_mega2=True)
        self.assertEqual(created["operation"], "link")
        self.assertTrue(fresh.read_text(encoding="utf-8").startswith("#\n# Warning"))
        mg.validate_committed_darwin_fstab(created, [{"source": "/dev/sdb1", "mount_point": "/srv/data"}])
        broken = directory / "fstab-broken"
        broken.write_text("UUID=AAA /srv/data apfs rw\n", encoding="utf-8")
        info = os.lstat(str(broken))
        fd = os.open(str(broken), os.O_RDWR)
        fake = {"path": str(broken), "fd": fd, "dev": info.st_dev, "ino": info.st_ino}
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.validate_committed_darwin_fstab(fake, owned)
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        os.close(fd)

    def test_dl50_class_b_failures_persist_freezing_failed(self):
        root = self.make_root()
        document = self.freeze_document()
        ran = []

        def failing_stage():
            raise mg.MigrateError("STORAGE_FENCE_UNPROVABLE", "stage1 failed")

        def second_stage():
            ran.append("stage2")
            return {"ok": True}

        result = mg.deliver_stages(authority_root=root, document=document,
                                   stage1=failing_stage, stage2=second_stage)
        self.assertFalse(result["ok"])
        self.assertEqual(result["failed_stage"], "stage1")
        self.assertEqual(ran, [])
        persisted = json.loads(mg.freeze_state_path(root).read_text(encoding="utf-8"))
        self.assertEqual(persisted["stage"], "freezing_failed")
        self.assertTrue(persisted["failed_stage"].startswith("stage1:"))
        self.assertFalse(persisted["frozen"])

        document = self.freeze_document()
        result = mg.deliver_stages(
            authority_root=root, document=document,
            stage1=lambda: {"fstab": "ok"},
            stage2=lambda: (_ for _ in ()).throw(mg.MigrateError("STORAGE_FENCE_UNPROVABLE", "stage2 failed")),
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["failed_stage"], "stage2")
        persisted = json.loads(mg.freeze_state_path(root).read_text(encoding="utf-8"))
        self.assertEqual(persisted["stage"], "freezing_failed")
        self.assertTrue(persisted["failed_stage"].startswith("stage2:"))

    def test_dl50_stage3_never_runs_before_stage2_and_issues_storage_fence_verified(self):
        root = self.make_root()
        document = self.freeze_document()
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.run_stage3(authority_root=root, document=document, unit_name="srv-data.mount", live_options="ro")
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertFalse((root / mg.STORAGE_FENCE_VERIFIED_NAME).exists())
        with self.assertRaises(mg.MigrateError) as missing:
            mg.read_storage_fence_verified(root)
        self.assertEqual(missing.exception.code, "STORAGE_FENCE_UNPROVABLE")
        document["stage2"] = {"complete": True, "detail": {"st_rdonly": True}}
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.run_stage3(authority_root=root, document=document, unit_name="srv-data.mount", live_options="rw,noatime")
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        issued = mg.run_stage3(authority_root=root, document=document, unit_name="srv-data.mount",
                               live_options="ro,relatime", frozen_proof=True)
        self.assertTrue(issued["storage_fence_verified"])
        proof = mg.read_storage_fence_verified(root)
        self.assertTrue(proof["storage_fence_verified"])
        self.assertEqual(proof["schema"], mg.STORAGE_FENCE_SCHEMA)
        path = root / mg.STORAGE_FENCE_VERIFIED_NAME
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

    def test_dl50_stage2_proves_st_rdonly_lv_attr_and_blockdev(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        host = FakeHost(answers=[
            ("lvchange", (0, "", "")),
            ("lvs", (0, "  -ri-a-----\n", "")),
            ("blockdev", (0, "1\n", "")),
            ("mount -o remount,ro", (0, "", "")),
        ])
        proof = mg.remount_group_ro(holder.name, host=host, statvfs=lambda path: VfsFlag(os.ST_RDONLY))
        self.assertTrue(proof["st_rdonly"])
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.remount_group_ro(holder.name, host=host, statvfs=lambda path: VfsFlag(0))
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        lvm = mg.lvm_group_read_only({"lv_path": "/dev/vg0/data"}, host=host)
        self.assertEqual(lvm["getro"], 1)
        self.assertEqual(lvm["lv_attr"], "-ri-a-----")
        writable = FakeHost(answers=[
            ("lvchange", (0, "", "")),
            ("lvs", (0, "  -wi-a-----\n", "")),
            ("blockdev", (0, "1\n", "")),
        ])
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.lvm_group_read_only({"lv_path": "/dev/vg0/data"}, host=writable)
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        wrong_ro = FakeHost(answers=[
            ("lvchange", (0, "", "")),
            ("lvs", (0, "  -ri-a-----\n", "")),
            ("blockdev", (0, "0\n", "")),
        ])
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.lvm_group_read_only({"lv_path": "/dev/vg0/data"}, host=wrong_ro)
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")

    def test_dl50_linux_stage1_rewrites_owned_entries_and_reconciles(self):
        root, layers, runs = self.make_layers()
        fstab = root / "etc-fstab"
        fstab.write_text("UUID=FOREIGN /foreign ext4 rw,noatime\nUUID=OWN /srv/data ext4 rw\n", encoding="utf-8")
        dropin = Path(layers[1]) / "srv-data.mount.d" / "10-first.conf"
        dropin.parent.mkdir(parents=True)
        dropin.write_text("[Unit]\nDescription=kept\n", encoding="utf-8")
        volatile = "/run/systemd/system/srv-data.mount.d/30-volatile.conf"
        host = FakeHost(answers=[
            ("findmnt --fstab --verify", (0, "", "")),
            ("systemctl show -p DropInPaths", (0, "DropInPaths=%s %s\n" % (dropin, volatile), "")),
            ("systemctl", (0, "", "")),
        ])
        owned = [{"source": "UUID=OWN", "mount_point": "/srv/data", "fs_type": "ext4", "options": "ro"}]
        result = mg.stage1_linux_fstab(
            str(fstab), owned, host=host, unit_name="srv-data.mount", layers=layers, extra_roots=runs,
            reader=lambda path: "[Unit]\nDescription=harmless\n",
        )
        written = fstab.read_text(encoding="utf-8")
        self.assertIn("UUID=FOREIGN /foreign ext4 rw,noatime", written)
        self.assertIn("UUID=OWN /srv/data ext4 ro", written)
        self.assertNotIn("UUID=OWN /srv/data ext4 rw", written)
        self.assertTrue(result["reconciled"]["matched"] == 1)
        failing = FakeHost(answers=[("findmnt --fstab --verify", (1, "", "bad fstab"))])
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.stage1_linux_fstab(str(fstab), owned, host=failing)
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertEqual(
            [path.name for path in root.iterdir() if path.name.endswith(".tmp")],
            [],
        )

    def test_dl50_stage1_and_dropin_and_stage2_failures_persist_freezing_failed(self):
        root = self.make_root()
        layers_root, layers, runs = self.make_layers()
        fstab = layers_root / "etc-fstab"
        fstab.write_text("UUID=OWN /srv/data ext4 rw\n", encoding="utf-8")
        owned = [{"source": "UUID=OWN", "mount_point": "/srv/data", "fs_type": "ext4", "options": "ro"}]
        ran = []

        document = self.freeze_document()
        failing = FakeHost(answers=[("findmnt --fstab --verify", (1, "", "bad fstab"))])
        result = mg.deliver_stages(
            authority_root=root, document=document,
            stage1=lambda: mg.stage1_linux_fstab(str(fstab), owned, host=failing),
            stage2=lambda: ran.append("stage2") or {"ok": True},
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["failed_stage"], "stage1")
        self.assertEqual(ran, [])
        persisted = json.loads(mg.freeze_state_path(root).read_text(encoding="utf-8"))
        self.assertEqual(persisted["stage"], "freezing_failed")
        self.assertTrue(persisted["failed_stage"].startswith("stage1:"))

        dropin = Path(layers[1]) / "srv-data.mount.d" / "10-first.conf"
        dropin.parent.mkdir(parents=True)
        dropin.write_text("[Unit]\nDescription=kept\n", encoding="utf-8")
        mismatch = FakeHost(answers=[
            ("findmnt --fstab --verify", (0, "", "")),
            ("systemctl show -p DropInPaths", (0, "DropInPaths=\n", "")),
            ("systemctl daemon-reload", (0, "", "")),
        ])
        document = self.freeze_document()
        result = mg.deliver_stages(
            authority_root=root, document=document,
            stage1=lambda: mg.stage1_linux_fstab(
                str(fstab), owned, host=mismatch, unit_name="srv-data.mount",
                layers=layers, extra_roots=runs,
                reader=lambda path: "[Unit]\nDescription=harmless\n",
            ),
            stage2=lambda: ran.append("stage2") or {"ok": True},
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["failed_stage"], "stage1")
        self.assertEqual(ran, [])
        persisted = json.loads(mg.freeze_state_path(root).read_text(encoding="utf-8"))
        self.assertEqual(persisted["stage"], "freezing_failed")
        self.assertIn("STORAGE_FENCE_UNPROVABLE", persisted["failed_stage"])

        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        host = FakeHost(answers=[("mount -o remount,ro", (0, "", ""))])
        document = self.freeze_document()
        result = mg.deliver_stages(
            authority_root=root, document=document,
            stage1=lambda: {"fstab": "ok"},
            stage2=lambda: mg.remount_group_ro(
                holder.name, host=host, statvfs=lambda path: VfsFlag(0),
            ),
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["failed_stage"], "stage2")
        persisted = json.loads(mg.freeze_state_path(root).read_text(encoding="utf-8"))
        self.assertEqual(persisted["stage"], "freezing_failed")
        self.assertTrue(persisted["failed_stage"].startswith("stage2:"))

    def test_dl50_fstab_rewrite_preserves_foreign_bytes_and_refuses_duplicates(self):
        owned = [{"source": "UUID=OWN", "mount_point": "/srv/data", "fs_type": "ext4", "options": "ro"}]
        text = (
            "# a foreign comment\n"
            "UUID=OTHER /other ext4 rw,noatime 0 2\n"
            "UUID=OWN\t/srv/data\text4\trw,noatime\t0 2\n"
        )
        rewritten, originals = mg._rewrite_owned_fstab(text, owned)
        self.assertIn("# a foreign comment", rewritten)
        self.assertIn("UUID=OTHER /other ext4 rw,noatime 0 2", rewritten)
        self.assertIn("UUID=OWN /srv/data ext4 ro 0 2", rewritten)
        self.assertNotIn("rw,noatime", rewritten.splitlines()[2])
        self.assertEqual(originals["/srv/data"], "UUID=OWN\t/srv/data\text4\trw,noatime\t0 2")
        duplicate = "UUID=A /srv/data ext4 rw\nUUID=B /srv/data ext4 ro\n"
        with self.assertRaises(mg.MigrateError) as ctx:
            mg._rewrite_owned_fstab(duplicate, owned)
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")

    def test_dl50_deliver_stages_persists_oserror_as_freezing_failed(self):
        root = self.make_root()
        document = self.freeze_document()
        result = mg.deliver_stages(
            authority_root=root, document=document,
            stage1=lambda: {"ok": True},
            stage2=lambda: (_ for _ in ()).throw(OSError(5, "I/O error")),
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["failed_stage"], "stage2")
        persisted = json.loads(mg.freeze_state_path(root).read_text(encoding="utf-8"))
        self.assertEqual(persisted["stage"], "freezing_failed")
        self.assertIn("STORAGE_FENCE_UNPROVABLE", persisted["failed_stage"])

    def test_dl50_fake_host_and_pg_refuse_unanswered_or_illegal_sql(self):
        host = FakeHost()
        rc, _out, err = host.run(["uname", "-s"])
        self.assertEqual(rc, 1)
        self.assertIn("unsupported host command", err)
        pg = FakePg()
        with self.assertRaises(AssertionError):
            pg.query("SELECT 1 FROM pg_database WHERE datname IN (%s)", (["mega2"],))
        with self.assertRaises(AssertionError):
            pg.query("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = ANY(%s)", (["mega2"],))
        docker = FakeDocker(containers={"mega2": container_doc("mega2")})
        rc, out, _err = docker.run(["inspect", "cid-mega2"])
        self.assertEqual(rc, 0)
        self.assertIn("cid-mega2", out)
        rc, _out, err = docker.run(["inspect", "com.docker.compose.service=mega2"])
        self.assertEqual(rc, 1)
        self.assertIn("no such container", err)


class MigrateCliEntryTests(unittest.TestCase):
    """GC-06: migrate helpers are reached from the real installer CLI."""

    def test_dl50_deploy_local_migrate_export_is_wired(self):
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
        err = io.StringIO()
        self.assertEqual(mg.migrate_cli(["export", "--intent=drill"], err=err), 2)
        self.assertIn("MIGRATE_EXPORT_NOT_YET_ENABLED", err.getvalue())

    def test_dl50_deploy_local_migrate_unfreeze_is_wired(self):
        script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        proc = subprocess.run(
            [str(script), *["migrate", "unfreeze"]],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("MIGRATE_DRIVERS_REQUIRED", proc.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)
        err = io.StringIO()
        with mock.patch.object(mg, "MIGRATE_UNFREEZE_CLI_OPEN", False):
            self.assertEqual(mg.migrate_cli(["unfreeze"], err=err), 2)
            self.assertIn("MIGRATE_UNFREEZE_NOT_YET_ENABLED", err.getvalue())
