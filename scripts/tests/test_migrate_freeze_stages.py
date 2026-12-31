"""DL-50: Stage 1+2 persistent delivery, Class B freezing_failed and Stage 3 storage_fence_verified."""
import fcntl
import hashlib
import io
import json
import os
import shutil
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


def setUpModule():
    """No test may resolve, let alone unfreeze, a real deployment of this machine."""
    deploy = tempfile.mkdtemp()
    unittest.addModuleCleanup(shutil.rmtree, deploy, True)
    patcher = mock.patch.dict(os.environ, {"MEGA2_DEPLOY_DIR": deploy})
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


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


def stage2_evidence(document, **detail):
    """What a complete Stage 2 reports: one kernel proof per planned mount."""
    return dict({
        "ok": True,
        "mounts": [{"mount_point": mount, "st_rdonly": True} for mount in document["mount_groups"]],
    }, **detail)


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
        document = mg.build_pre_freeze_state(
            tx_id="tx-1", project="mega2", freeze_seq=7, services=services, freeze_manifest=manifest,
        )
        # Stage 1+2 may only start from the persisted Phase 1 record.
        document["stage"] = "phase1"
        return document

    def plan_mounts(self, document, mounts):
        """Persist the planned mount set with its full per-mount identities."""
        document["mount_groups"] = {str(mount): ["data"] for mount in mounts}
        document["stage3_groups"] = {str(mount): dict(plan) for mount, plan in mounts.items()}
        return document

    def deliver_ok(self, root, document, *, stage2_detail=None):
        return mg.deliver_stages(
            authority_root=root, document=document,
            stage1=lambda: {"ok": True, "fstab": "ok"},
            stage2=lambda: stage2_evidence(document, **(stage2_detail or {})),
        )

    def linux_fstab(self, rows):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        path = Path(holder.name) / "fstab"
        path.write_text("".join("%s %s ext4 %s 0 2\n" % row for row in rows), encoding="utf-8")
        return path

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
        self.assertGreaterEqual(validated["entries"], 2)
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
        self.assertIsNone(fake["fd"])
        dup = directory / "fstab-dup"
        dup.write_text("UUID=AAA /srv/data apfs ro\nUUID=AAA /srv/data apfs ro\n", encoding="utf-8")
        info = os.lstat(str(dup))
        fd = os.open(str(dup), os.O_RDWR)
        fake_dup = {"path": str(dup), "fd": fd, "dev": info.st_dev, "ino": info.st_ino}
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.validate_committed_darwin_fstab(fake_dup, owned)
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertIsNone(fake_dup["fd"])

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
            stage1=lambda: {"ok": True, "fstab": "ok"},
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
            mg.run_stage3(authority_root=root, document=document, unit_name="srv-data.mount")
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertFalse((root / mg.STORAGE_FENCE_VERIFIED_NAME).exists())
        with self.assertRaises(mg.MigrateError) as missing:
            mg.read_storage_fence_verified(root)
        self.assertEqual(missing.exception.code, "STORAGE_FENCE_UNPROVABLE")
        document["stage2"] = {"complete": True, "detail": {"st_rdonly": True}}
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.run_stage3(authority_root=root, document=document, unit_name="srv-data.mount")
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertFalse((root / mg.STORAGE_FENCE_VERIFIED_NAME).exists())

    def test_dl50_stage3_requires_persisted_stage2_and_every_backend(self):
        root = self.make_root()
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        mount_a = Path(holder.name) / "a"
        mount_b = Path(holder.name) / "b"
        mount_a.mkdir()
        mount_b.mkdir()
        document = self.plan_mounts(self.freeze_document(), {
            str(mount_a): {"mount_point": str(mount_a), "unit_name": "srv-a.mount", "source": "UUID=A"},
            str(mount_b): {"mount_point": str(mount_b), "unit_name": "srv-b.mount", "source": "UUID=B"},
        })
        delivered = self.deliver_ok(root, document)
        self.assertTrue(delivered["ok"])
        host = FakeHost(answers=[
            ("systemctl show -p Options srv-a.mount", (0, "Options=ro,relatime\n", "")),
            ("systemctl show -p Options srv-b.mount", (0, "Options=ro\n", "")),
        ])
        groups = [
            {"mount_point": str(mount_a), "unit_name": "srv-a.mount", "source": "UUID=A"},
            {"mount_point": str(mount_b), "unit_name": "srv-b.mount", "source": "UUID=B"},
        ]
        fstab = self.linux_fstab([
            ("UUID=A", str(mount_a), "ro"), ("UUID=B", str(mount_b), "ro"),
        ])
        issued = mg.run_stage3(
            authority_root=root, document=document, host=host, groups=groups, frozen_proof=True,
            layers=[], extra_roots=[], fstab_path=str(fstab),
            statvfs=lambda path: VfsFlag(os.ST_RDONLY),
        )
        self.assertTrue(issued["storage_fence_verified"])
        self.assertEqual(len(issued["groups"]), 2)
        proof = mg.read_storage_fence_verified(root, tx_id="tx-1")
        self.assertTrue(proof["storage_fence_verified"])
        self.assertEqual(proof["schema"], mg.STORAGE_FENCE_SCHEMA)
        self.assertEqual(stat.S_IMODE(os.stat(root / mg.STORAGE_FENCE_VERIFIED_NAME).st_mode), 0o600)
        failed = self.freeze_document()
        mg.write_pre_freeze_state(root, failed)
        mg.record_freezing_failed(root, failed, "stage2:STORAGE_FENCE_UNPROVABLE")
        self.assertFalse((root / mg.STORAGE_FENCE_VERIFIED_NAME).exists())
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.run_stage3(authority_root=root, document=failed, host=host, groups=groups, frozen_proof=True,
                          layers=[], extra_roots=[], fstab_path=str(fstab),
                          statvfs=lambda path: VfsFlag(os.ST_RDONLY))
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")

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
            str(fstab), owned, host=host, layers=layers, extra_roots=runs,
            reader=lambda path: "[Unit]\nDescription=harmless\n",
        )
        written = fstab.read_text(encoding="utf-8")
        self.assertIn("UUID=FOREIGN /foreign ext4 rw,noatime", written)
        self.assertIn("UUID=OWN /srv/data ext4 ro", written)
        self.assertNotIn("UUID=OWN /srv/data ext4 rw", written)
        self.assertTrue(result["reconciled"]["matched"] == 1)
        failing = FakeHost(answers=[("findmnt --fstab --verify", (1, "", "bad fstab"))])
        authority = self.make_root()
        document = self.freeze_document()
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.stage1_linux_fstab(
                str(fstab), owned, host=failing, systemd=False,
                authority_root=authority, document=document,
            )
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        persisted = json.loads(mg.freeze_state_path(authority).read_text(encoding="utf-8"))
        self.assertIn("/srv/data", persisted["fstab"]["original_lines"])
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
            stage1=lambda: mg.stage1_linux_fstab(str(fstab), owned, host=failing, systemd=False),
            stage2=lambda: ran.append("stage2") or {"ok": True, "st_rdonly": True},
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
            stage2=lambda: ran.append("stage2") or {"ok": True, "st_rdonly": True},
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
            stage1=lambda: {"ok": True, "fstab": "ok"},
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
        self.assertIn("UUID=OWN /srv/data ext4 ro,noatime 0 2", rewritten.replace("\t", " "))
        self.assertIn("noatime", rewritten.splitlines()[2])
        self.assertNotIn("rw,noatime", rewritten.splitlines()[2])
        self.assertEqual(originals["/srv/data"], "UUID=OWN\t/srv/data\text4\trw,noatime\t0 2")
        duplicate = "UUID=A /srv/data ext4 rw\nUUID=B /srv/data ext4 ro\n"
        with self.assertRaises(mg.MigrateError) as ctx:
            mg._rewrite_owned_fstab(duplicate, owned)
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        swaps = "UUID=S1 none swap sw 0 0\nUUID=S2 none swap sw 0 0\nUUID=OWN /srv/data ext4 rw,noatime 0 2\n"
        rewritten_swaps, _originals = mg._rewrite_owned_fstab(swaps, owned)
        self.assertIn("UUID=S1 none swap sw 0 0", rewritten_swaps)
        self.assertIn("UUID=S2 none swap sw 0 0", rewritten_swaps)
        self.assertIn("ro,noatime", rewritten_swaps)
        tricky = "UUID=rw /srv/data ext4 rw,noatime 0 2\n"
        rewritten_tricky, _originals = mg._rewrite_owned_fstab(
            tricky, [{"source": "UUID=rw", "mount_point": "/srv/data", "fs_type": "ext4", "options": "ro"}],
        )
        self.assertEqual(rewritten_tricky, "UUID=rw /srv/data ext4 ro,noatime 0 2\n")

    def test_dl50_deliver_stages_persists_oserror_as_freezing_failed(self):
        root = self.make_root()
        document = self.freeze_document()
        result = mg.deliver_stages(
            authority_root=root, document=document,
            stage1=lambda: {"ok": True, "st_rdonly": True},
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
            capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL,
        )
        # Post-127 the cutover export gate is open: the bundle reaches the handler,
        # which refuses for the missing cutover bundle instead of the closed gate.
        self.assertEqual(proc.returncode, 2)
        self.assertIn("CUTOVER_BUNDLE_REQUIRED", proc.stderr)
        self.assertNotIn("MIGRATE_CUTOVER_NOT_YET_ENABLED", proc.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)
        drill = subprocess.run(
            [str(script), *["--non-interactive", "migrate", "export", "--intent=drill"]],
            capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL,
        )
        self.assertEqual(drill.returncode, 2)
        self.assertIn("DRILL_CONSISTENT_SOURCE_REQUIRED", drill.stderr)
        self.assertNotIn("MIGRATE_EXPORT_NOT_YET_ENABLED", drill.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", drill.stderr)
        err = io.StringIO()
        self.assertEqual(mg.migrate_cli(["export", "--intent=drill"], err=err), 2)
        self.assertIn("DRILL_CONSISTENT_SOURCE_REQUIRED", err.getvalue())
        self.assertNotIn("MIGRATE_EXPORT_NOT_YET_ENABLED", err.getvalue())
        # The closed-gate mapping still holds when the drill export gate is injected closed.
        closed = io.StringIO()
        with mock.patch.object(mg, "MIGRATE_DRILL_EXPORT_CLI_OPEN", False):
            self.assertEqual(mg.migrate_cli(["export", "--intent=drill"], err=closed), 2)
        self.assertIn("MIGRATE_EXPORT_NOT_YET_ENABLED", closed.getvalue())
        self.assertNotIn("DRILL_CONSISTENT_SOURCE_REQUIRED", closed.getvalue())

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


class FreezeStagesHardeningTests(TempRootMixin, unittest.TestCase):
    """DL-50 R3: scanner reuse, native delivery, locks, masks and Darwin commit."""

    def make_layers(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        root = Path(holder.name)
        layers = [str(root / layer.lstrip("/")) for layer in pp.PERSISTENT_SYSTEMD_LAYERS]
        runs = [str(root / layer.lstrip("/")) for layer in pp.RUN_SYSTEMD_LAYERS]
        return root, layers, runs

    def test_dl50_owned_freeze_dropin_is_not_a_conflict_and_symlink_dir_is(self):
        root, layers, runs = self.make_layers()
        owned = Path(layers[1]) / "srv-data.mount.d"
        owned.mkdir(parents=True)
        (owned / "99-mega2-freeze.conf").write_text("[Mount]\nOptions=ro\n", encoding="utf-8")
        conflicts = mg.conflicting_mount_dropins(
            "srv-data.mount", branch="native", layers=layers, extra_roots=[],
        )
        self.assertEqual(conflicts, [])
        linked = Path(layers[1]) / "srv-blob.mount.d"
        os.symlink(str(owned), str(linked))
        blocked = mg.conflicting_mount_dropins(
            "srv-blob.mount", branch="native", layers=layers, extra_roots=[],
        )
        self.assertTrue(any(item.get("reason") == "symlink" for item in blocked))
        not_dir = Path(layers[1]) / "srv-other.mount.d"
        not_dir.write_text("not a directory\n", encoding="utf-8")
        refused = mg.conflicting_mount_dropins(
            "srv-other.mount", branch="native", layers=layers, extra_roots=[],
        )
        self.assertTrue(any(item.get("reason") == "not_directory" for item in refused))

    def test_dl50_empty_or_masked_unit_does_not_fall_back_to_fstab(self):
        root, layers, runs = self.make_layers()
        unit = Path(layers[0]) / "srv-data.mount"
        unit.parent.mkdir(parents=True)
        unit.write_text("", encoding="utf-8")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.persistent_mount_ro_proof(
                "/srv/data", "srv-data.mount",
                fstab_entry={"What": "/dev/x", "Where": "/srv/data", "Options": "ro"},
                layers=layers, extra_roots=[],
            )
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        unit.write_text("[Mount]\nOptions=ro\n", encoding="utf-8")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.persistent_mount_ro_proof(
                "/srv/data", "srv-data.mount",
                fstab_entry={"What": "/dev/x", "Where": "/srv/data", "Options": "ro"},
                layers=layers, extra_roots=[],
            )
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        parsed = pp.parse_mount_dropin("[Mount]\nOptions=ro,\\\nrw\n")
        self.assertIn("rw", parsed["Options"])

    def test_dl50_linux_stage1_reconciles_every_derived_unit(self):
        root, layers, runs = self.make_layers()
        fstab = root / "etc-fstab"
        fstab.write_text("UUID=A /srv/a ext4 rw\nUUID=B /srv/b ext4 rw\n", encoding="utf-8")
        host = FakeHost(answers=[
            ("findmnt --fstab --verify", (0, "", "")),
            ("systemctl daemon-reload", (0, "", "")),
            ("systemctl show -p DropInPaths srv-a.mount", (0, "DropInPaths=\n", "")),
            ("systemctl show -p DropInPaths srv-b.mount", (0, "DropInPaths=\n", "")),
        ])
        owned = [
            {"source": "UUID=A", "mount_point": "/srv/a", "fs_type": "ext4", "options": "ro"},
            {"source": "UUID=B", "mount_point": "/srv/b", "fs_type": "ext4", "options": "ro"},
        ]
        result = mg.stage1_linux_fstab(str(fstab), owned, host=host, layers=layers, extra_roots=runs)
        queried = [argv[-1] for argv in host.calls if argv[:3] == ["systemctl", "show", "-p"]]
        self.assertEqual(queried, ["srv-a.mount", "srv-b.mount"])
        self.assertEqual(len(result["reconciled_units"]), 2)
        self.assertIn("UUID=A /srv/a ext4 ro", fstab.read_text(encoding="utf-8"))
        self.assertIn("UUID=B /srv/b ext4 ro", fstab.read_text(encoding="utf-8"))

    def test_dl50_native_stage1_writes_the_freeze_dropin(self):
        root, layers, runs = self.make_layers()
        unit = Path(layers[1]) / "srv-data.mount"
        unit.parent.mkdir(parents=True)
        unit.write_text("[Mount]\nWhat=/dev/x\nWhere=/srv/data\nOptions=rw\n", encoding="utf-8")
        dropin = Path(layers[1]) / "srv-data.mount.d" / "99-mega2-freeze.conf"
        host = FakeHost(answers=[
            ("systemctl daemon-reload", (0, "", "")),
            ("systemctl show -p LoadState", (0, "LoadState=loaded\nFragmentPath=%s\nOptions=ro\n" % unit, "")),
            ("systemctl show -p DropInPaths", (0, "DropInPaths=%s\n" % dropin, "")),
        ])
        owned = [{"source": "/dev/x", "mount_point": "/srv/data", "fs_type": "ext4", "options": "ro"}]
        result = mg.stage1_linux_fstab(
            str(root / "unused-fstab"), owned, host=host, layers=layers, extra_roots=runs,
            reader=lambda path: Path(path).read_text(encoding="utf-8"),
        )
        self.assertEqual(result["branch"], "native")
        self.assertTrue(dropin.is_file())
        self.assertIn("Options=ro", dropin.read_text(encoding="utf-8"))

    def test_dl50_darwin_stage1_commits_every_group_once(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        directory = Path(holder.name)
        fstab = directory / "fstab"
        fstab.write_text("UUID=OTHER /other apfs rw\n", encoding="utf-8")
        host = FakeHost(answers=[
            ("ps -axo comm=", (0, "launchd\n", "")),
            ("pgrep -x vifs", (1, "", "")),
        ])
        groups = [
            {"mount_point": "/srv/a", "volume_uuid": "AAA", "fs_type": "apfs", "options": "ro"},
            {"mount_point": "/srv/b", "volume_uuid": "BBB", "fs_type": "apfs", "options": "ro"},
        ]
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.stage1_darwin_fstab(str(fstab), groups[:1], host=host, phase1_complete=False)
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        result = mg.stage1_darwin_fstab(str(fstab), groups, host=host, phase1_complete=True)
        written = fstab.read_text(encoding="utf-8")
        self.assertIn("UUID=AAA /srv/a apfs ro", written)
        self.assertIn("UUID=BBB /srv/b apfs ro", written)
        self.assertIn("UUID=OTHER /other apfs rw", written)
        self.assertEqual(result["groups"], 2)
        self.assertTrue(result["validated"]["validated"])

    def test_dl50_linux_stage1_refuses_a_symlinked_fstab(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        directory = Path(holder.name)
        real = directory / "real-fstab"
        real.write_text("UUID=OWN /srv/data ext4 rw\n", encoding="utf-8")
        link = directory / "fstab"
        os.symlink(str(real), str(link))
        host = FakeHost(answers=[("findmnt --fstab --verify", (0, "", ""))])
        owned = [{"source": "UUID=OWN", "mount_point": "/srv/data", "fs_type": "ext4", "options": "ro"}]
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.stage1_linux_fstab(str(link), owned, host=host, systemd=False)
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertEqual(real.read_text(encoding="utf-8"), "UUID=OWN /srv/data ext4 rw\n")

    def test_dl50_stage2_refuses_nonzero_host_status(self):
        host = FakeHost(answers=[
            ("lvchange", (1, "", "lvchange failed")),
            ("mount -o remount,ro", (1, "", "remount failed")),
        ])
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.remount_group_ro("/srv/data", host=host, statvfs=lambda path: VfsFlag(os.ST_RDONLY))
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.lvm_group_read_only({"lv_path": "/dev/vg0/data"}, host=host)
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")

    def test_dl50_symlink_dropin_and_reload_failure_refuse(self):
        root, layers, runs = self.make_layers()
        dropin_dir = Path(layers[1]) / "srv-data.mount.d"
        dropin_dir.mkdir(parents=True)
        target = root / "real.conf"
        target.write_text("[Mount]\nOptions=ro\n", encoding="utf-8")
        os.symlink(str(target), str(dropin_dir / "10-first.conf"))
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.persistent_mount_ro_proof(
                "/srv/data", "srv-data.mount",
                fstab_entry={"What": "/dev/x", "Where": "/srv/data", "Options": "ro"},
                layers=layers, extra_roots=[],
            )
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        fstab = root / "etc-fstab"
        fstab.write_text("UUID=OWN /srv/data ext4 rw\n", encoding="utf-8")
        host = FakeHost(answers=[
            ("findmnt --fstab --verify", (0, "", "")),
            ("systemctl daemon-reload", (1, "", "reload failed")),
        ])
        owned = [{"source": "UUID=OWN", "mount_point": "/srv/data", "fs_type": "ext4", "options": "ro"}]
        with self.assertRaises(mg.MigrateError) as reload_ctx:
            mg.stage1_linux_fstab(str(fstab), owned, host=host, layers=layers, extra_roots=runs)
        self.assertEqual(reload_ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        matched = ["/etc/systemd/system/srv-data.mount.d/10-first.conf"]
        extra = FakeHost(answers=[(
            "systemctl show -p DropInPaths",
            (0, "DropInPaths=%s /etc/systemd/system/srv-data.mount.d/99-extra.conf\n" % matched[0], ""),
        )])
        with self.assertRaises(mg.MigrateError) as extra_ctx:
            mg.reconcile_systemd_dropins(extra, "srv-data.mount", matched, reader=lambda path: "[Unit]\n")
        self.assertEqual(extra_ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        fresh = root / "created-fstab"
        created = mg.commit_fstab_once(
            str(fresh), "UUID=OWN /srv/data ext4 ro\n", existed_before=False, created_by_mega2=True,
        )
        mg.validate_committed_darwin_fstab(created, [{"source": "UUID=OWN", "mount_point": "/srv/data"}])
        with self.assertRaises(mg.MigrateError) as conflict:
            mg.commit_fstab_once(
                str(fresh), "UUID=OWN /srv/data ext4 ro\n", existed_before=False, created_by_mega2=True,
            )
        self.assertEqual(conflict.exception.code, "FSTAB_CREATE_CONFLICT")


class FreezeStagesR4Tests(TempRootMixin, unittest.TestCase):
    """DL-50 R4: every R3 finding has a failing test that only the fix satisfies."""

    def make_layers(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        root = Path(holder.name)
        layers = [str(root / layer.lstrip("/")) for layer in pp.PERSISTENT_SYSTEMD_LAYERS]
        runs = [str(root / layer.lstrip("/")) for layer in pp.RUN_SYSTEMD_LAYERS]
        return root, layers, runs

    def phase1_document(self, mounts=None):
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
        document = mg.build_pre_freeze_state(
            tx_id="tx-1", project="mega2", freeze_seq=7,
            services={"mega2": mg.absent_service_tuple("mega2")}, freeze_manifest=manifest,
        )
        document["stage"] = "phase1"
        mounts = mounts or {"/srv/data": {"mount_point": "/srv/data"}}
        document["mount_groups"] = {str(key): ["data"] for key in mounts}
        document["stage3_groups"] = {str(key): dict(value) for key, value in mounts.items()}
        return document

    def deliver_ok(self, root, document, *, stage2_detail=None):
        return mg.deliver_stages(
            authority_root=root, document=document,
            stage1=lambda: {"ok": True, "fstab": "ok"},
            stage2=lambda: stage2_evidence(document, **(stage2_detail or {})),
        )

    def fstab_file(self, rows):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        path = Path(holder.name) / "fstab"
        path.write_text("".join("%s %s ext4 %s 0 2\n" % row for row in rows), encoding="utf-8")
        return path

    def mount_dirs(self, names):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        root = Path(holder.name)
        mounts = {}
        for name in names:
            path = root / name
            path.mkdir()
            mounts[name] = path
        return root, mounts

    def live_host(self, units):
        return FakeHost(answers=[
            ("systemctl show -p Options %s" % unit, (0, "Options=ro\n", "")) for unit in units
        ])

    # --- codex P1-1 / claude P1-4 -------------------------------------------

    def test_dl50_stage3_derives_groups_from_the_persisted_record_and_rejects_subsets(self):
        root, mounts = self.mount_dirs(["a", "b"])
        a, b = (str(mounts["a"]), str(mounts["b"]))
        document = self.phase1_document({
            a: {"mount_point": a, "unit_name": "srv-a.mount", "source": "UUID=A"},
            b: {"mount_point": b, "unit_name": "srv-b.mount", "source": "UUID=B"},
        })
        self.deliver_ok(root, document)
        fstab = self.fstab_file([("UUID=A", a, "ro"), ("UUID=B", b, "ro")])
        host = self.live_host(["srv-a.mount", "srv-b.mount"])
        common = dict(
            authority_root=root, document=document, host=host, layers=[], extra_roots=[],
            fstab_path=str(fstab), frozen_proof=True,
            statvfs=lambda path: VfsFlag(os.ST_RDONLY),
        )
        for bad in (iter(()), iter([{"mount_point": a}]), [], [{"mount_point": a}],
                    [{"mount_point": a}, {"mount_point": a}],
                    [{"mount_point": a}, {"mount_point": "/srv/unknown"}]):
            with self.assertRaises(mg.MigrateError) as ctx:
                mg.run_stage3(groups=bad, **common)
            self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
            self.assertFalse((root / mg.STORAGE_FENCE_VERIFIED_NAME).exists())

        mismatch = [{"mount_point": a, "unit_name": "srv-a.mount", "source": "UUID=A"},
                    {"mount_point": b, "unit_name": "srv-b.mount", "source": "UUID=OTHER"}]
        with self.assertRaises(mg.MigrateError) as wrong:
            mg.run_stage3(groups=mismatch, **common)
        self.assertEqual(wrong.exception.code, "STORAGE_FENCE_UNPROVABLE")

        derived = mg.run_stage3(groups=None, **common)
        self.assertEqual(len(derived["groups"]), 2)
        supplied = mg.run_stage3(groups=[
            {"mount_point": a, "unit_name": "srv-a.mount", "source": "UUID=A"},
            {"mount_point": b, "unit_name": "srv-b.mount", "source": "UUID=B"},
        ], **common)
        self.assertEqual(len(supplied["groups"]), 2)

        missing_tx = self.phase1_document({a: {"mount_point": a}})
        missing_tx["tx_id"] = ""
        mg.write_pre_freeze_state(root, missing_tx)
        self.deliver_ok(root, missing_tx)
        with self.assertRaises(mg.MigrateError) as no_tx:
            mg.run_stage3(groups=None, **common)
        self.assertEqual(no_tx.exception.code, "STORAGE_FENCE_UNPROVABLE")

    # --- codex P1-2 / claude P1-1 -------------------------------------------

    def test_dl50_linux_stage3_reads_the_real_fstab_row_and_keeps_a_non_systemd_route(self):
        root, mounts = self.mount_dirs(["a"])
        a = str(mounts["a"])
        document = self.phase1_document({a: {"mount_point": a, "source": "UUID=A"}})
        self.deliver_ok(root, document)
        common = dict(
            authority_root=root, document=document, layers=[], extra_roots=[],
            frozen_proof=True, systemd=False,
            statvfs=lambda path: VfsFlag(os.ST_RDONLY),
        )
        rw_fstab = self.fstab_file([("UUID=A", a, "rw")])
        with self.assertRaises(mg.MigrateError) as writable:
            mg.run_stage3(host=None, groups=None, fstab_path=str(rw_fstab), **common)
        self.assertEqual(writable.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertFalse((root / mg.STORAGE_FENCE_VERIFIED_NAME).exists())

        missing = Path(rw_fstab).parent / "absent-fstab"
        with self.assertRaises(mg.MigrateError) as absent:
            mg.run_stage3(host=None, groups=None, fstab_path=str(missing), **common)
        self.assertEqual(absent.exception.code, "STORAGE_FENCE_UNPROVABLE")

        wrong_source = self.fstab_file([("UUID=OTHER", a, "ro")])
        with self.assertRaises(mg.MigrateError) as source:
            mg.run_stage3(host=None, groups=None, fstab_path=str(wrong_source), **common)
        self.assertEqual(source.exception.code, "STORAGE_FENCE_UNPROVABLE")

        host = FakeHost()
        ro_fstab = self.fstab_file([("UUID=A", a, "ro,relatime")])
        issued = mg.run_stage3(host=host, groups=None, fstab_path=str(ro_fstab), **common)
        self.assertTrue(issued["storage_fence_verified"])
        self.assertEqual(issued["groups"][0]["persistent_options"], "ro,relatime")
        self.assertEqual(host.calls, [])

    # --- codex P1-3 / claude P2-4 -------------------------------------------

    def test_dl50_deliver_stages_requires_phase1_and_explicit_success(self):
        root = self.make_root()
        document = self.phase1_document()
        document["stage"] = "prepared"
        ran = []
        result = mg.deliver_stages(
            authority_root=root, document=document,
            stage1=lambda: ran.append("stage1") or {"ok": True},
            stage2=lambda: ran.append("stage2") or {"ok": True},
        )
        self.assertFalse(result["ok"])
        self.assertEqual(ran, [])
        self.assertEqual(result["failed_stage"], "stage1")

        document = self.phase1_document()
        negative = mg.deliver_stages(
            authority_root=root, document=document,
            stage1=lambda: {"ok": False, "st_rdonly": False},
            stage2=lambda: ran.append("stage2") or {"ok": True},
        )
        self.assertFalse(negative["ok"])
        self.assertEqual(negative["failed_stage"], "stage1")

        document = self.phase1_document()
        second = mg.deliver_stages(
            authority_root=root, document=document,
            stage1=lambda: {"ok": True, "fstab": "ok"},
            stage2=lambda: {"ok": False, "st_rdonly": False},
        )
        self.assertFalse(second["ok"])
        self.assertEqual(second["failed_stage"], "stage2")

        document = self.phase1_document()
        self.deliver_ok(root, document)
        persisted = json.loads(mg.freeze_state_path(root).read_text(encoding="utf-8"))
        self.assertEqual(persisted["stage"], "stage2")
        self.assertTrue(persisted["stage2"]["complete"])
        document["stage"] = "phase1"
        result = mg.deliver_stages(
            authority_root=root, document=document,
            stage1=lambda: (_ for _ in ()).throw(mg.MigrateError("STORAGE_FENCE_UNPROVABLE", "boom")),
            stage2=lambda: stage2_evidence(document),
        )
        self.assertFalse(result["ok"])
        persisted = json.loads(mg.freeze_state_path(root).read_text(encoding="utf-8"))
        self.assertEqual(persisted["stage"], "freezing_failed")
        self.assertFalse(persisted["stage2"]["complete"])

        document = self.phase1_document()
        with self.assertRaises(KeyboardInterrupt):
            mg.deliver_stages(
                authority_root=root, document=document,
                stage1=lambda: (_ for _ in ()).throw(KeyboardInterrupt()),
                stage2=lambda: stage2_evidence(document),
            )
        persisted = json.loads(mg.freeze_state_path(root).read_text(encoding="utf-8"))
        self.assertEqual(persisted["stage"], "freezing_failed")

    # --- codex P1-4 / claude P2-5 -------------------------------------------

    def test_dl50_stage3_lvm_evidence_is_per_mount_per_lv_and_never_mutates(self):
        root, mounts = self.mount_dirs(["a", "b"])
        a, b = (str(mounts["a"]), str(mounts["b"]))
        lvm_a = {"lv_path": "/dev/vg/a", "mount_point": a, "lv_attr": "-ri-a-----", "getro": 1}
        lvm_b = {"lv_path": "/dev/vg/b", "mount_point": b, "lv_attr": "-ri-a-----", "getro": 1}
        document = self.phase1_document({
            a: {"mount_point": a, "source": "UUID=A", "unit_name": "srv-a.mount", "lvm": {"lv_path": "/dev/vg/a"}},
            b: {"mount_point": b, "source": "UUID=B", "unit_name": "srv-b.mount", "lvm": {"lv_path": "/dev/vg/b"}},
        })
        document["lvm"] = {"volumes": [{"lv_path": lv, "lv_uuid": "uuid-" + lv}
                             for lv in ("/dev/vg/a", "/dev/vg/b")]}
        self.deliver_ok(root, document, stage2_detail={"lvm": {a: lvm_a, b: lvm_b}})
        fstab = self.fstab_file([("UUID=A", a, "ro"), ("UUID=B", b, "ro")])
        host = self.live_host(["srv-a.mount", "srv-b.mount"])
        common = dict(
            authority_root=root, document=document, host=host, layers=[], extra_roots=[],
            fstab_path=str(fstab), frozen_proof=True, groups=None,
            statvfs=lambda path: VfsFlag(os.ST_RDONLY),
        )
        issued = mg.run_stage3(**common)
        self.assertEqual(len(issued["groups"]), 2)
        self.assertFalse(any("lvchange" in " ".join(argv) for argv in host.calls))

        for mutation in (
            {a: lvm_a, b: dict(lvm_b, lv_attr="-wi-a-----")},
            {a: lvm_a, b: dict(lvm_b, getro=0)},
            {a: lvm_a},
            {a: lvm_a, b: dict(lvm_b, lv_path="/dev/vg/other")},
        ):
            document = self.phase1_document({
                a: {"mount_point": a, "source": "UUID=A", "unit_name": "srv-a.mount", "lvm": {"lv_path": "/dev/vg/a"}},
                b: {"mount_point": b, "source": "UUID=B", "unit_name": "srv-b.mount", "lvm": {"lv_path": "/dev/vg/b"}},
            })
            (root / mg.STORAGE_FENCE_VERIFIED_NAME).unlink(missing_ok=True)
            document["lvm"] = {"volumes": [{"lv_path": lv, "lv_uuid": "uuid-" + lv}
                                 for lv in ("/dev/vg/a", "/dev/vg/b")]}
            # Stage 2 itself refuses the evidence, so the freeze is durably `freezing_failed` ...
            failed = self.deliver_ok(root, document, stage2_detail={"lvm": mutation})
            self.assertEqual((failed["ok"], failed["failed_stage"]), (False, "stage2"), mutation)
            persisted = mg.read_pre_freeze_state(root)
            self.assertFalse(persisted["stage2"]["complete"])
            self.assertEqual(persisted["stage"], "freezing_failed")
            # ... and Stage 3 has nothing to stand on.
            with self.assertRaises(mg.MigrateError) as ctx:
                mg.run_stage3(**common)
            self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
            self.assertFalse((root / mg.STORAGE_FENCE_VERIFIED_NAME).exists())

        (root / mg.STORAGE_FENCE_VERIFIED_NAME).unlink(missing_ok=True)
        bypass = self.phase1_document({
            a: {"mount_point": a, "source": "UUID=A", "unit_name": "srv-a.mount", "lvm": {"lv_path": "/dev/vg/a"}},
            b: {"mount_point": b, "source": "UUID=B", "unit_name": "srv-b.mount", "lvm": {"lv_path": "/dev/vg/b"}},
        })
        bypass["lvm"] = {"volumes": [{"lv_path": lv, "lv_uuid": "uuid-" + lv}
                             for lv in ("/dev/vg/a", "/dev/vg/b")]}
        self.deliver_ok(root, bypass, stage2_detail={"lvm": {a: lvm_a, b: lvm_b}})
        # A record whose Stage 2 evidence was cut down after the fact still fails Stage 3.
        tampered = mg.read_pre_freeze_state(root)
        tampered["stage2"]["detail"]["lvm"] = {"lv_path": "/dev/vg/a", "lv_attr": "-ri-a-----", "getro": 1}
        mg.write_pre_freeze_state(root, tampered)
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.run_stage3(groups=[
                {"mount_point": a, "source": "UUID=A", "lvm_proved": True},
                {"mount_point": b, "source": "UUID=B", "lvm_proved": True},
            ], **{key: value for key, value in common.items() if key != "groups"})
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")

    # --- codex P1-5, P1-6 / claude P1-2, P2-1, P2-2 -------------------------

    def native_host(self, unit, dropin, *, load_state="loaded", fragment=None):
        return FakeHost(answers=[
            ("systemctl daemon-reload", (0, "", "")),
            ("systemctl show -p LoadState",
             (0, "LoadState=%s\nFragmentPath=%s\n" % (load_state, fragment or unit), "")),
            ("systemctl show -p DropInPaths", (0, "DropInPaths=%s\n" % dropin, "")),
        ])

    def test_dl50_native_dropin_preserves_options_and_is_atomic_and_journaled(self):
        root, layers, runs = self.make_layers()
        authority = self.make_root()
        document = self.phase1_document()
        unit = Path(layers[1]) / "srv-data.mount"
        unit.parent.mkdir(parents=True)
        unit.write_text(
            "[Mount]\nWhat=/dev/x\nWhere=/srv/data\nType=btrfs\nOptions=subvol=@data,noatime,nofail,rw\n",
            encoding="utf-8",
        )
        dropin = Path(layers[1]) / "srv-data.mount.d" / "99-mega2-freeze.conf"
        owned = [{"source": "/dev/x", "mount_point": "/srv/data", "fs_type": "btrfs", "options": "rw"}]
        result = mg.stage1_linux_fstab(
            str(root / "unused-fstab"), owned,
            host=self.native_host(unit, dropin), layers=layers, extra_roots=runs,
            reader=lambda path: Path(path).read_text(encoding="utf-8"),
            authority_root=authority, document=document,
        )
        self.assertEqual(result["branch"], "native")
        self.assertEqual(
            dropin.read_text(encoding="utf-8"), mg.freeze_dropin_body("subvol=@data,noatime,nofail,rw"),
        )
        self.assertIn("ro", dropin.read_text(encoding="utf-8").split("=", 1)[1])
        self.assertNotIn("rw", dropin.read_text(encoding="utf-8").split("=", 1)[1])
        self.assertIn("subvol=@data", dropin.read_text(encoding="utf-8"))
        self.assertIn("nofail", dropin.read_text(encoding="utf-8"))
        persisted = json.loads(mg.freeze_state_path(authority).read_text(encoding="utf-8"))
        journal = persisted["systemd"]["freeze_dropins"][str(dropin)]
        self.assertIsNone(journal["preimage"])
        self.assertFalse(journal["existed_before"])

        dropin.write_text("[Mount]\nOptions=ro,OPERATOR\n", encoding="utf-8")
        mg.stage1_linux_fstab(
            str(root / "unused-fstab"), owned,
            host=self.native_host(unit, dropin), layers=layers, extra_roots=runs,
            reader=lambda path: Path(path).read_text(encoding="utf-8"),
            authority_root=authority, document=document,
        )
        persisted = json.loads(mg.freeze_state_path(authority).read_text(encoding="utf-8"))
        journal = persisted["systemd"]["freeze_dropins"][str(dropin)]
        self.assertEqual(journal["preimage"], "[Mount]\nOptions=ro,OPERATOR\n")
        self.assertEqual(journal["preimage_sha256"], hashlib.sha256(b"[Mount]\nOptions=ro,OPERATOR\n").hexdigest())
        self.assertTrue(journal["existed_before"])
        self.assertEqual(
            [path.name for path in dropin.parent.iterdir() if path.name.endswith(".tmp")], [],
        )

        dropin.write_text("[Mount]\nOptions=ro,KEEP\n", encoding="utf-8")
        original = dropin.read_bytes()
        with mock.patch.object(mg.os, "write", side_effect=OSError(5, "I/O error")):
            with self.assertRaises(OSError):
                mg.install_freeze_dropin("srv-data.mount", layers=layers, options="ro")
        self.assertEqual(dropin.read_bytes(), original)

        with mock.patch.object(mg.os, "write", return_value=0):
            with self.assertRaises(OSError):
                mg.install_freeze_dropin("srv-data.mount", layers=layers, options="ro")
        self.assertEqual(dropin.read_bytes(), original)

        with self.assertRaises(mg.MigrateError) as bad_state:
            mg.stage1_linux_fstab(
                str(root / "unused-fstab"), owned,
                host=self.native_host(unit, dropin, load_state="bad-setting"),
                layers=layers, extra_roots=runs,
                reader=lambda path: Path(path).read_text(encoding="utf-8"),
                authority_root=authority, document=document,
            )
        self.assertEqual(bad_state.exception.code, "STORAGE_FENCE_UNPROVABLE")

        class RemovingHost(FakeHost):
            def run(self, argv):
                argv = [str(part) for part in argv]
                if argv[:2] == ["systemctl", "daemon-reload"]:
                    dropin.unlink()
                    (Path(layers[1]) / "srv-data.mount").write_text(
                        "[Mount]\nWhat=/dev/x\nWhere=/srv/data\nOptions=ro\n", encoding="utf-8",
                    )
                return super().run(argv)

        with self.assertRaises(mg.MigrateError) as missing:
            mg.stage1_linux_fstab(
                str(root / "unused-fstab"), owned,
                host=RemovingHost(answers=[
                    ("systemctl daemon-reload", (0, "", "")),
                    ("systemctl show -p LoadState",
                     (0, "LoadState=loaded\nFragmentPath=%s\n" % unit, "")),
                    ("systemctl show -p DropInPaths", (0, "DropInPaths=\n", "")),
                ]),
                layers=layers, extra_roots=runs,
                reader=lambda path: Path(path).read_text(encoding="utf-8"),
                authority_root=authority, document=document,
            )
        self.assertEqual(missing.exception.code, "STORAGE_FENCE_UNPROVABLE")

    def test_dl50_mixed_native_and_fstab_groups_keep_both_branch_journals(self):
        root, layers, runs = self.make_layers()
        authority = self.make_root()
        document = self.phase1_document()
        unit = Path(layers[1]) / "srv-data.mount"
        unit.parent.mkdir(parents=True)
        unit.write_text("[Mount]\nWhat=/dev/x\nWhere=/srv/data\nOptions=rw\n", encoding="utf-8")
        dropin = Path(layers[1]) / "srv-data.mount.d" / "99-mega2-freeze.conf"
        fstab = root / "etc-fstab"
        fstab.write_text("UUID=B /srv/b ext4 rw 0 2\n", encoding="utf-8")
        owned = [
            {"source": "/dev/x", "mount_point": "/srv/data", "fs_type": "ext4", "options": "rw"},
            {"source": "UUID=B", "mount_point": "/srv/b", "fs_type": "ext4", "options": "rw"},
        ]
        host = FakeHost(answers=[
            ("systemctl daemon-reload", (0, "", "")),
            ("systemctl show -p LoadState",
             (0, "LoadState=loaded\nFragmentPath=%s\n" % unit, "")),
            ("systemctl show -p DropInPaths srv-b.mount", (0, "DropInPaths=\n", "")),
            ("systemctl show -p DropInPaths", (0, "DropInPaths=%s\n" % dropin, "")),
            ("findmnt --fstab --verify", (0, "", "")),
        ])
        result = mg.stage1_linux_fstab(
            str(fstab), owned, host=host, layers=layers, extra_roots=runs,
            reader=lambda path: Path(path).read_text(encoding="utf-8"),
            authority_root=authority, document=document,
        )
        self.assertIsNotNone(result["native"])
        persisted = json.loads(mg.freeze_state_path(authority).read_text(encoding="utf-8"))
        # The native branch owns a drop-in, not an fstab row.
        self.assertEqual(persisted["fstab"]["original_lines"], {"/srv/b": "UUID=B /srv/b ext4 rw 0 2"})
        self.assertEqual([row["mount_point"] for row in persisted["fstab"]["owned_entries"]], ["/srv/b"])
        self.assertEqual(
            persisted["fstab"]["stage1_branches"]["native"]["original_lines"], {"/srv/data": str(dropin)},
        )
        self.assertIn("native", persisted["fstab"]["stage1_branches"])
        self.assertIn("fstab", persisted["fstab"]["stage1_branches"])

    # --- codex P1-7 ---------------------------------------------------------

    def darwin_host(self):
        return FakeHost(answers=[
            ("ps -axo comm=", (0, "launchd\n", "")),
            ("pgrep -x vifs", (1, "", "")),
        ])

    def test_dl50_stage2_must_prove_every_planned_mount_and_only_recorded_volumes(self):
        mounts = {"/srv/a": {"mount_point": "/srv/a"}, "/srv/b": {"mount_point": "/srv/b"}}
        proof = lambda mount, flag=True: {"mount_point": mount, "st_rdonly": flag}
        for detail, message in (
            ({"ok": True}, "/srv/a,/srv/b"),
            ({"ok": True, "st_rdonly": True}, "/srv/a,/srv/b"),
            ({"ok": True, "mounts": [proof("/srv/a")]}, "/srv/b"),
            ({"ok": True, "mounts": [proof("/srv/a"), {"mount_point": "/srv/b"}]}, "/srv/b"),
            ({"ok": True, "mounts": [proof("/srv/a"), proof("/srv/b")],
              "lvm": {"/srv/a": {"lv_path": "/dev/vg/a", "lv_attr": "-ri-a-----", "getro": 1}}}, None),
        ):
            root = self.make_root()
            document = self.phase1_document(mounts)
            result = mg.deliver_stages(authority_root=root, document=document,
                                       stage1=lambda: {"ok": True}, stage2=lambda: detail)
            self.assertFalse(result["ok"], detail)
            self.assertEqual(result["failed_stage"], "stage2")
            self.assertFalse(mg.read_pre_freeze_state(root)["stage2"]["complete"])
            with self.assertRaises(mg.MigrateError) as ctx:
                mg.require_stage2_coverage(self.phase1_document(mounts), detail)
            if message:
                self.assertTrue(ctx.exception.message.endswith("for " + message), ctx.exception.message)
            else:
                self.assertEqual(ctx.exception.code, "FREEZE_RECOVERY_INCOMPLETE")
        empty = self.phase1_document(mounts)
        empty["mount_groups"] = {}
        with self.assertRaises(mg.MigrateError):
            mg.require_stage2_coverage(empty, {"ok": True, "mounts": []})

    def test_dl92_stage1_fstab_rows_return_byte_for_byte(self):
        original = "# host table\nUUID=A  /srv/a ext4 rw,noatime 0 2\nUUID=X /other ext4 rw 0 2\n"
        for system in ("Linux", "Darwin"):
            holder = tempfile.TemporaryDirectory()
            self.addCleanup(holder.cleanup)
            fstab = Path(holder.name) / "fstab"
            fstab.write_text(original, encoding="utf-8")
            authority = self.make_root()
            document = self.phase1_document()
            owned = [{"source": "UUID=A", "mount_point": "/srv/a", "fs_type": "ext4", "options": "rw,noatime"}]
            if system == "Linux":
                mg.stage1_linux_fstab(
                    str(fstab), owned, systemd=False, authority_root=authority, document=document,
                    host=FakeHost(answers=[("findmnt --fstab --verify", (0, "", ""))]),
                )
            else:
                mg.stage1_darwin_fstab(str(fstab), owned, host=self.darwin_host(), phase1_complete=True,
                                       authority_root=authority, document=document)
            self.assertIn("ro,noatime", fstab.read_text(encoding="utf-8"))
            persisted = mg.read_pre_freeze_state(authority)
            self.assertEqual(persisted["fstab"]["owned_entries"], [
                {"source": "UUID=A", "mount_point": "/srv/a", "fs_type": "ext4", "options": "ro,noatime"},
            ])
            host = self.darwin_host() if system == "Darwin" else None
            mg._restore_fstab_once(authority, persisted, host=host)
            self.assertEqual(fstab.read_text(encoding="utf-8"), original, system)

    def test_dl92_a_table_mega2_created_is_removed_again_and_resumes_when_gone(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        fstab = Path(holder.name) / "fstab"
        authority = self.make_root()
        document = self.phase1_document()
        groups = [{"mount_point": "/srv/data", "volume_uuid": "AAA", "fs_type": "apfs", "options": "rw"}]
        mg.stage1_darwin_fstab(str(fstab), groups, host=self.darwin_host(), phase1_complete=True,
                               authority_root=authority, document=document)
        persisted = mg.read_pre_freeze_state(authority)
        self.assertTrue(persisted["fstab"]["created_by_mega2"])
        busy = FakeHost(answers=[("ps -axo comm=", (0, "vifs\n", "")), ("pgrep -x vifs", (0, "9\n", ""))])
        with self.assertRaises(mg.MigrateError) as ctx:
            mg._restore_fstab_once(authority, dict(persisted), host=busy)
        self.assertEqual(ctx.exception.code, "FSTAB_LOCK_BUSY")
        self.assertTrue(fstab.exists())
        interrupted = json.loads(json.dumps(persisted))
        self.assertTrue(mg._restore_fstab_once(authority, persisted, host=self.darwin_host())["removed"])
        self.assertFalse(fstab.exists())
        self.assertFalse(mg._restore_fstab_once(None, interrupted, host=self.darwin_host())["removed"])

    def test_dl92_an_fstab_write_without_owned_rows_is_not_silently_skipped(self):
        for fstab in ({"path": "/etc/fstab", "creation_intent": {"committed": True}},
                      {"path": "/etc/fstab", "owned_entries": [], "stage1_branches": {"fstab": {}}}):
            with self.assertRaises(mg.MigrateError) as ctx:
                mg._restore_fstab_once(None, {"fstab": fstab})
            self.assertEqual(ctx.exception.code, "FREEZE_RECOVERY_INCOMPLETE")
        mg.require_fstab_recovery_record({"path": "/etc/fstab", "stage1_branches": {"native": {}}})

    def test_dl109_stage1_refuses_an_fstab_that_changed_since_class_a(self):
        def class_a(path):
            return mg.recovery_records_from_class_a(
                {"platform": {"darwin": {"existence": mg.probe_fstab_existence(str(path))}}},
                system="Darwin", fstab_path=str(path),
            )["fstab"]

        groups = [{"mount_point": "/srv/a", "volume_uuid": "AAA", "fs_type": "apfs", "options": "rw"}]
        for before, after in (
            ("UUID=X /other apfs rw\n", "UUID=Y /other apfs rw\n"),
            ("UUID=X /other apfs rw\n", None),
            (None, "UUID=X /other apfs rw\n"),
        ):
            holder = tempfile.TemporaryDirectory()
            self.addCleanup(holder.cleanup)
            path = Path(holder.name) / "fstab"
            if before is not None:
                path.write_text(before, encoding="utf-8")
            document = self.phase1_document()
            document["fstab"] = class_a(path)
            if after is None:
                path.unlink()
            else:
                path.write_text(after, encoding="utf-8")
            with self.assertRaises(mg.MigrateError) as ctx:
                mg.stage1_darwin_fstab(str(path), groups, host=self.darwin_host(), phase1_complete=True,
                                       authority_root=self.make_root(), document=document)
            self.assertEqual(ctx.exception.code, mg.FSTAB_ENTRY_CONFLICT)
            self.assertEqual(path.read_text(encoding="utf-8") if path.exists() else None, after)

    def test_dl50_darwin_creation_normalizes_before_link_and_journals_creation_intent(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        fstab = Path(holder.name) / "fstab"
        authority = self.make_root()
        document = self.phase1_document()
        groups = [{"mount_point": "/srv/data", "volume_uuid": "AAA", "fs_type": "apfs", "options": "rw,noauto"}]
        result = mg.stage1_darwin_fstab(
            str(fstab), groups, host=self.darwin_host(), phase1_complete=True,
            authority_root=authority, document=document,
        )
        self.assertTrue(result["validated"]["validated"])
        written = fstab.read_text(encoding="utf-8")
        self.assertTrue(written.startswith("#\n# Warning"))
        self.assertIn("UUID=AAA /srv/data apfs ro,noauto", written)
        self.assertNotIn("rw,noauto", written)
        persisted = json.loads(mg.freeze_state_path(authority).read_text(encoding="utf-8"))
        intent = persisted["fstab"]["creation_intent"]
        self.assertTrue(intent["created_by_mega2"])
        self.assertTrue(intent["committed"])
        self.assertEqual(intent["operation"], "link")
        self.assertIn("staged_ino", intent)

        fstab.unlink(missing_ok=True)
        document = self.phase1_document()
        result = mg.deliver_stages(
            authority_root=authority, document=document,
            stage1=lambda: {"ok": True, "fstab": "ok"},
            stage2=lambda: stage2_evidence(document),
        )
        self.assertTrue(result["ok"])

        fstab.unlink(missing_ok=True)
        document = self.phase1_document()
        failing = mg.stage1_darwin_fstab
        with mock.patch.object(mg.os, "write", side_effect=OSError(5, "I/O error")):
            with self.assertRaises(OSError):
                failing(str(fstab), groups, host=self.darwin_host(), phase1_complete=True,
                        authority_root=authority, document=document)
        persisted = json.loads(mg.freeze_state_path(authority).read_text(encoding="utf-8"))
        self.assertFalse(fstab.exists())
        self.assertIn("staged_ino", persisted["fstab"]["creation_intent"])

        document = self.phase1_document()
        result = mg.deliver_stages(
            authority_root=authority, document=document,
            stage1=lambda: mg.stage1_darwin_fstab(
                str(fstab), groups, host=self.darwin_host(), phase1_complete=True,
                authority_root=authority, document=document,
            ),
            stage2=lambda: stage2_evidence(document),
        )
        self.assertTrue(result["ok"])
        self.assertIn("identity", result["stage1"])

        def failing_parent(fd, **kwargs):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError(5, "parent sync failed")
            return mg.full_fsync(fd, **kwargs)

        document = self.phase1_document()
        with self.assertRaises(OSError):
            mg.stage1_darwin_fstab(
                str(fstab), groups, host=self.darwin_host(), phase1_complete=True,
                authority_root=authority, document=document, fullfsync=failing_parent,
            )
        persisted = json.loads(mg.freeze_state_path(authority).read_text(encoding="utf-8"))
        self.assertTrue(persisted["fstab"]["creation_intent"]["committed"])
        self.assertIn("dev", persisted["fstab"]["creation_intent"])

        document = self.phase1_document()
        result = mg.deliver_stages(
            authority_root=authority, document=document,
            stage1=lambda: mg.stage1_darwin_fstab(
                str(fstab), groups, host=self.darwin_host(), phase1_complete=True,
                authority_root=authority, document=document,
            ),
            stage2=lambda: (_ for _ in ()).throw(OSError(5, "I/O error")),
        )
        self.assertFalse(result["ok"])
        self.assertIsNotNone(result["identity"])

    def test_dl50_darwin_commit_validation_counts_fsync_and_binds_identity(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        directory = Path(holder.name)
        owned = [{"source": "/dev/sdb1", "mount_point": "/srv/data", "fs_type": "ext4", "options": "ro"}]
        fresh = directory / "fstab"
        committed = mg.commit_fstab_once(
            str(fresh), mg.render_fstab(owned, created_by_mega2=True),
            existed_before=False, created_by_mega2=True,
        )
        calls = []

        def counting(fd, **kwargs):
            calls.append(fd)
            return mg.full_fsync(fd, **kwargs)

        validated = mg.validate_committed_darwin_fstab(committed, owned, fullfsync=counting)
        self.assertEqual(len(calls), 4)
        self.assertTrue(validated["validated"])

        other = directory / "other"
        other.write_text("UUID=AAA /srv/data apfs rw\n", encoding="utf-8")
        with self.assertRaises(mg.MigrateError) as unlocked:
            mg.commit_fstab_once(str(other), "UUID=AAA /srv/data apfs ro\n",
                                 existed_before=True, created_by_mega2=False)
        self.assertEqual(unlocked.exception.code, "STORAGE_FENCE_UNPROVABLE")

        handle = mg.acquire_darwin_fstab_lock(str(other))
        committed = mg.commit_fstab_once(
            str(other), mg.render_fstab([{"volume_uuid": "AAA", "mount_point": "/srv/data",
                                          "fs_type": "apfs", "options": "rw"}]),
            existed_before=True, created_by_mega2=False, lock_handle=handle,
        )
        committed["ino"] += 1
        with self.assertRaises(mg.MigrateError) as mismatched:
            mg.validate_committed_darwin_fstab(committed, [{"volume_uuid": "AAA", "mount_point": "/srv/data"}])
        self.assertEqual(mismatched.exception.code, "STORAGE_FENCE_UNPROVABLE")
        mg.release_darwin_fstab_lock(handle)

    def test_dl50_darwin_remount_argv_and_vifs_precheck(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        host = FakeHost(answers=[("/sbin/mount", (0, "", ""))])
        mg.remount_group_ro(holder.name, system="Darwin", host=host,
                            statvfs=lambda path: VfsFlag(os.ST_RDONLY))
        self.assertEqual(host.calls[0], ["/sbin/mount", "-u", "-o", "rdonly", holder.name])
        busy = FakeHost(answers=[
            ("ps -axo comm=", (0, "launchd\n", "")),
            ("pgrep -x vifs", (0, "vifs\n", "")),
        ])
        with self.assertRaises(mg.MigrateError):
            mg.darwin_vifs_precheck(busy)

    # --- codex P2-1 ---------------------------------------------------------

    def test_dl50_dash_prefix_specificity_prefers_the_longest_prefix(self):
        self.assertEqual(pp.dropin_dir_names("srv-data-logs.mount"), [
            "srv-data-logs.mount.d", "srv-data-.mount.d", "srv-.mount.d", "mount.d",
        ])
        root, layers, runs = self.make_layers()
        short = Path(layers[1]) / "srv-.mount.d"
        short.mkdir(parents=True)
        (short / "10-first.conf").write_text("[Mount]\nOptions=ro\n", encoding="utf-8")
        specific = Path(layers[1]) / "srv-data-.mount.d"
        specific.mkdir(parents=True)
        (specific / "10-first.conf").write_text("[Mount]\nOptions=rw\n", encoding="utf-8")
        result = pp.evaluate_persistent_systemd_mount(
            "/srv/data/logs", "srv-data-logs.mount",
            fstab_entry={"What": "/dev/x", "Where": "/srv/data/logs", "Type": "ext4", "Options": "ro"},
            layers=layers, extra_roots=[],
        )
        self.assertEqual(result["persistent_options"], "rw")
        self.assertIn(str(specific / "10-first.conf"), result["matched_dropins"])
        self.assertNotIn(str(short / "10-first.conf"), result["matched_dropins"])
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.persistent_mount_ro_proof(
                "/srv/data/logs", "srv-data-logs.mount",
                fstab_entry={"What": "/dev/x", "Where": "/srv/data/logs", "Type": "ext4", "Options": "ro"},
                layers=layers, extra_roots=[],
            )
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")

        (short / "10-first.conf").write_text("[Mount]\nOptions=rw\n", encoding="utf-8")
        (specific / "10-first.conf").write_text("[Mount]\nOptions=ro\n", encoding="utf-8")
        proof = mg.persistent_mount_ro_proof(
            "/srv/data/logs", "srv-data-logs.mount",
            fstab_entry={"What": "/dev/x", "Where": "/srv/data/logs", "Type": "ext4", "Options": "rw"},
            layers=layers, extra_roots=[],
        )
        self.assertEqual(proof["persistent_options"], "ro")
        self.assertNotIn(str(short / "10-first.conf"), proof["matched_dropins"])

    def test_dl50_prefix_and_mount_dot_d_directories_are_honoured(self):
        root, layers, runs = self.make_layers()
        generic = Path(layers[1]) / "mount.d"
        generic.mkdir(parents=True)
        (generic / "05-generic.conf").write_text("[Mount]\nOptions=noatime\n", encoding="utf-8")
        specific = Path(layers[1]) / "srv-.mount.d"
        specific.mkdir(parents=True)
        (specific / "10-first.conf").write_text("[Mount]\nOptions=ro\n", encoding="utf-8")
        result = pp.evaluate_persistent_systemd_mount(
            "/srv/data", "srv-data.mount",
            fstab_entry={"What": "/dev/x", "Where": "/srv/data", "Type": "ext4", "Options": "rw"},
            layers=layers, extra_roots=runs,
        )
        self.assertIn(str(generic / "05-generic.conf"), result["matched_dropins"])
        self.assertIn(str(specific / "10-first.conf"), result["matched_dropins"])
        self.assertTrue(all(not path.startswith("/run/") for path in result["matched_dropins"]))

    # --- claude P2-3 --------------------------------------------------------

    def test_dl50_comment_lines_inside_a_continuation_are_ignored(self):
        parsed = pp.parse_mount_dropin("[Mount]\nOptions=ro,\\\n# note\nrw\n")
        self.assertIn("ro", parsed["Options"])
        self.assertIn("rw", parsed["Options"])
        self.assertNotIn("# note", parsed["Options"])
        parsed = pp.parse_mount_dropin("[Mount]\nOptions=ro,\\\n; note\nrw\n")
        self.assertIn("rw", parsed["Options"])
        with self.assertRaises(ValueError):
            pp.parse_mount_dropin("[Mount]\nOptions=ro,\\\n")

    # --- claude P2-4 --------------------------------------------------------

    def test_dl50_storage_fence_proof_is_transaction_bound_and_cleared_on_failure(self):
        root = self.make_root()
        proof = {
            "schema": mg.STORAGE_FENCE_SCHEMA, "tx_id": "tx-1",
            "storage_fence_verified": True, "groups": [],
        }
        path = root / mg.STORAGE_FENCE_VERIFIED_NAME
        path.write_text(json.dumps(proof), encoding="utf-8")
        self.assertEqual(mg.read_storage_fence_verified(root, tx_id="tx-1")["tx_id"], "tx-1")
        with self.assertRaises(mg.MigrateError) as other:
            mg.read_storage_fence_verified(root, tx_id="tx-2")
        self.assertEqual(other.exception.code, "STORAGE_FENCE_UNPROVABLE")
        document = self.phase1_document()
        mg.record_freezing_failed(root, document, "stage2:STORAGE_FENCE_UNPROVABLE")
        self.assertFalse(path.exists())
        with self.assertRaises(mg.MigrateError):
            mg.read_storage_fence_verified(root)

    # --- claude P2-7 / codex P2-2 -------------------------------------------

    def test_dl50_unit_name_pins_one_entry_only_and_intents_are_open_post_127(self):
        root, layers, runs = self.make_layers()
        fstab = root / "etc-fstab"
        fstab.write_text("UUID=A /srv/a ext4 rw\nUUID=B /srv/b ext4 rw\n", encoding="utf-8")
        owned = [
            {"source": "UUID=A", "mount_point": "/srv/a", "fs_type": "ext4", "options": "ro"},
            {"source": "UUID=B", "mount_point": "/srv/b", "fs_type": "ext4", "options": "ro"},
        ]
        host = FakeHost(answers=[
            ("findmnt --fstab --verify", (0, "", "")),
            ("systemctl daemon-reload", (0, "", "")),
            ("systemctl show -p DropInPaths srv-pinned.mount", (0, "DropInPaths=\n", "")),
            ("systemctl show -p DropInPaths srv-a.mount", (0, "DropInPaths=\n", "")),
            ("systemctl show -p DropInPaths srv-b.mount", (0, "DropInPaths=\n", "")),
        ])
        with self.assertRaises(mg.MigrateError) as ambiguous:
            mg.stage1_linux_fstab(str(fstab), owned, host=host, unit_name="srv-pinned.mount",
                                  layers=layers, extra_roots=runs)
        self.assertEqual(ambiguous.exception.code, "STORAGE_FENCE_UNPROVABLE")
        result = mg.stage1_linux_fstab(str(fstab), owned[:1], host=host, unit_name="srv-pinned.mount",
                                       layers=layers, extra_roots=runs)
        queried = [argv[-1] for argv in host.calls if argv[:3] == ["systemctl", "show", "-p"]]
        self.assertIn("srv-pinned.mount", queried)
        self.assertNotIn("srv-a.mount", queried)
        self.assertEqual(result["branch"], "fstab")

        script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        for argv, code, closed_code in (
            (["migrate", "export", "--intent=cutover"], "CUTOVER_BUNDLE_REQUIRED", "MIGRATE_CUTOVER_NOT_YET_ENABLED"),
            (["--non-interactive", "migrate", "export", "--intent=drill"], "DRILL_CONSISTENT_SOURCE_REQUIRED",
             "MIGRATE_EXPORT_NOT_YET_ENABLED"),
        ):
            proc = subprocess.run(
                [str(script), *argv],
                capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL,
            )
            self.assertEqual(proc.returncode, 2)
            self.assertIn(code, proc.stderr)
            self.assertNotIn(closed_code, proc.stderr)
            self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)


class FreezeStagesR4GateTests(TempRootMixin, unittest.TestCase):
    """DL-50 R4: the remaining Stage 3, Darwin and delivery gates."""

    def make_layers(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        root = Path(holder.name)
        layers = [str(root / layer.lstrip("/")) for layer in pp.PERSISTENT_SYSTEMD_LAYERS]
        runs = [str(root / layer.lstrip("/")) for layer in pp.RUN_SYSTEMD_LAYERS]
        return root, layers, runs

    def phase1_document(self, mounts=None):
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
        document = mg.build_pre_freeze_state(
            tx_id="tx-1", project="mega2", freeze_seq=7,
            services={"mega2": mg.absent_service_tuple("mega2")}, freeze_manifest=manifest,
        )
        document["stage"] = "phase1"
        mounts = mounts or {"/srv/data": {"mount_point": "/srv/data"}}
        document["mount_groups"] = {str(key): ["data"] for key in mounts}
        document["stage3_groups"] = {str(key): dict(value) for key, value in mounts.items()}
        return document

    def deliver_ok(self, root, document, *, stage2_detail=None):
        return mg.deliver_stages(
            authority_root=root, document=document,
            stage1=lambda: {"ok": True, "fstab": "ok"},
            stage2=lambda: stage2_evidence(document, **(stage2_detail or {})),
        )

    def mount_dir(self, name="a"):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        path = Path(holder.name) / name
        path.mkdir()
        return str(path)

    def fstab_file(self, rows):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        path = Path(holder.name) / "fstab"
        path.write_text("".join("%s %s ext4 %s 0 2\n" % row for row in rows), encoding="utf-8")
        return path

    def prepared(self, *, stage="stage2", complete=True, tx_id="tx-1", mount=None):
        root = self.make_root()
        mount = mount or self.mount_dir()
        document = self.phase1_document({mount: {"mount_point": mount, "source": "UUID=A"}})
        if tx_id is not None:
            document["tx_id"] = tx_id
        self.deliver_ok(root, document)
        persisted = json.loads(mg.freeze_state_path(root).read_text(encoding="utf-8"))
        persisted["stage"] = stage
        persisted["tx_id"] = tx_id if tx_id is not None else ""
        if not complete:
            persisted["stage2"] = {"complete": False}
            persisted["stage1"] = {"complete": False}
        mg.write_pre_freeze_state(root, persisted)
        fstab = self.fstab_file([("UUID=A", mount, "ro")])
        host = FakeHost(answers=[("systemctl show -p Options", (0, "Options=ro\n", ""))])
        return root, document, mount, fstab, host

    def test_dl50_stage3_refuses_a_stale_stage_incomplete_flags_and_a_foreign_transaction(self):
        root, document, mount, fstab, host = self.prepared()
        persisted = json.loads(mg.freeze_state_path(root).read_text(encoding="utf-8"))
        persisted["tx_id"] = ""
        persisted["stage"] = "stage2"
        persisted["stage1"] = {"complete": True}
        persisted["stage2"] = {"complete": True}
        mg.write_pre_freeze_state(root, persisted)
        with self.assertRaises(mg.MigrateError) as no_tx:
            mg.run_stage3(
                authority_root=root, document=document, host=host, layers=[], extra_roots=[],
                fstab_path=str(fstab), frozen_proof=True, groups=None,
                statvfs=lambda path: VfsFlag(os.ST_RDONLY),
            )
        self.assertEqual(no_tx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertIn("no tx_id", no_tx.exception.message)

        for kwargs, label in (
            ({"stage": "stage1"}, "stage"),
            ({"complete": False}, "complete"),
        ):
            root, document, mount, fstab, host = self.prepared(**kwargs)
            with self.assertRaises(mg.MigrateError) as ctx:
                mg.run_stage3(
                    authority_root=root, document=document, host=host, layers=[], extra_roots=[],
                    fstab_path=str(fstab), frozen_proof=True, groups=None,
                    statvfs=lambda path: VfsFlag(os.ST_RDONLY),
                )
            self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE", label)
            self.assertFalse((root / mg.STORAGE_FENCE_VERIFIED_NAME).exists(), label)

        root, document, mount, fstab, host = self.prepared()
        with self.assertRaises(mg.MigrateError) as foreign:
            mg.run_stage3(
                authority_root=root, document={"tx_id": "tx-other"}, host=host, layers=[], extra_roots=[],
                fstab_path=str(fstab), frozen_proof=True, groups=None,
                statvfs=lambda path: VfsFlag(os.ST_RDONLY),
            )
        self.assertEqual(foreign.exception.code, "STORAGE_FENCE_UNPROVABLE")

        writable = FakeHost(answers=[("systemctl show -p Options", (0, "Options=rw\n", ""))])
        with self.assertRaises(mg.MigrateError) as live:
            mg.run_stage3(
                authority_root=root, document=document, host=writable, layers=[], extra_roots=[],
                fstab_path=str(fstab), frozen_proof=True, groups=None,
                statvfs=lambda path: VfsFlag(os.ST_RDONLY),
            )
        self.assertEqual(live.exception.code, "STORAGE_FENCE_UNPROVABLE")

        with self.assertRaises(mg.MigrateError) as still_rw:
            mg.run_stage3(
                authority_root=root, document=document, host=host, layers=[], extra_roots=[],
                fstab_path=str(fstab), frozen_proof=True, groups=None,
                statvfs=lambda path: VfsFlag(0),
            )
        self.assertEqual(still_rw.exception.code, "STORAGE_FENCE_UNPROVABLE")

    def test_dl50_stage3_refuses_generators_and_mismatched_unit_identities(self):
        root, document, mount, fstab, host = self.prepared()
        host = FakeHost(answers=[
            ("systemctl show -p Options srv-a.mount", (0, "Options=ro\n", "")),
            ("systemctl show -p Options srv-other.mount", (0, "Options=ro\n", "")),
        ])
        persisted = json.loads(mg.freeze_state_path(root).read_text(encoding="utf-8"))
        persisted["stage3_groups"] = {mount: {"mount_point": mount, "source": "UUID=A",
                                              "unit_name": "srv-a.mount"}}
        mg.write_pre_freeze_state(root, persisted)
        common = dict(
            authority_root=root, document=document, host=host, layers=[], extra_roots=[],
            fstab_path=str(fstab), frozen_proof=True,
            statvfs=lambda path: VfsFlag(os.ST_RDONLY),
        )
        generator = (item for item in [{"mount_point": mount, "source": "UUID=A",
                                        "unit_name": "srv-a.mount"}])
        with self.assertRaises(mg.MigrateError) as lazy:
            mg.run_stage3(groups=generator, **common)
        self.assertEqual(lazy.exception.code, "STORAGE_FENCE_UNPROVABLE")

        with self.assertRaises(mg.MigrateError) as unit:
            mg.run_stage3(groups=[{"mount_point": mount, "source": "UUID=A",
                                   "unit_name": "srv-other.mount"}], **common)
        self.assertEqual(unit.exception.code, "STORAGE_FENCE_UNPROVABLE")

    def test_dl50_darwin_stage3_requires_a_unique_ro_row_and_st_rdonly(self):
        mount = self.mount_dir()
        root = self.make_root()
        document = self.phase1_document({mount: {"mount_point": mount, "source": "UUID=A", "backend": "darwin"}})
        self.deliver_ok(root, document)
        rw = self.fstab_file([("UUID=A", mount, "rw")])
        common = dict(
            authority_root=root, document=document, system="Darwin", groups=None,
            layers=[], extra_roots=[], frozen_proof=True,
            statvfs=lambda path: VfsFlag(os.ST_RDONLY),
        )
        with self.assertRaises(mg.MigrateError) as writable:
            mg.run_stage3(fstab_path=str(rw), **common)
        self.assertEqual(writable.exception.code, "STORAGE_FENCE_UNPROVABLE")
        ro = self.fstab_file([("UUID=A", mount, "ro")])
        issued = mg.run_stage3(fstab_path=str(ro), **common)
        self.assertEqual(issued["groups"][0]["backend"], "darwin")
        with self.assertRaises(mg.MigrateError) as live:
            mg.run_stage3(fstab_path=str(ro), **{**common, "statvfs": lambda path: VfsFlag(0)})
        self.assertEqual(live.exception.code, "STORAGE_FENCE_UNPROVABLE")

    def test_dl50_native_refuses_a_drop_in_missing_from_the_unmodified_evaluation(self):
        root, layers, runs = self.make_layers()
        authority = self.make_root()
        document = self.phase1_document()
        unit = Path(layers[1]) / "srv-data.mount"
        unit.parent.mkdir(parents=True)
        unit.write_text("[Mount]\nWhat=/dev/x\nWhere=/srv/data\nOptions=rw\n", encoding="utf-8")
        dropin = Path(layers[1]) / "srv-data.mount.d" / "99-mega2-freeze.conf"
        owned = [{"source": "/dev/x", "mount_point": "/srv/data", "fs_type": "ext4", "options": "rw"}]

        class VanishingHost(FakeHost):
            def run(self, argv):
                argv = [str(part) for part in argv]
                if argv[:2] == ["systemctl", "daemon-reload"] and dropin.exists():
                    dropin.unlink()
                    unit.write_text(
                        "[Mount]\nWhat=/dev/x\nWhere=/srv/data\nOptions=ro\n", encoding="utf-8",
                    )
                return super().run(argv)

        host = VanishingHost(answers=[
            ("systemctl daemon-reload", (0, "", "")),
            ("systemctl show -p LoadState",
             (0, "LoadState=loaded\nFragmentPath=%s\n" % unit, "")),
            ("systemctl show -p DropInPaths", (0, "DropInPaths=%s\n" % dropin, "")),
        ])
        with self.assertRaises(mg.MigrateError) as absent:
            mg.stage1_linux_fstab(
                str(root / "unused-fstab"), owned, host=host, layers=layers, extra_roots=runs,
                reader=lambda path: Path(path).read_text(encoding="utf-8"),
                authority_root=authority, document=document,
            )
        self.assertEqual(absent.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertIn("absent from the persistent evaluation", absent.exception.message)

    def test_dl50_native_reconciliation_refuses_a_mismatched_dropin_paths(self):
        root, layers, runs = self.make_layers()
        authority = self.make_root()
        document = self.phase1_document()
        unit = Path(layers[1]) / "srv-data.mount"
        unit.parent.mkdir(parents=True)
        unit.write_text("[Mount]\nWhat=/dev/x\nWhere=/srv/data\nOptions=rw\n", encoding="utf-8")
        dropin = Path(layers[1]) / "srv-data.mount.d" / "99-mega2-freeze.conf"
        owned = [{"source": "/dev/x", "mount_point": "/srv/data", "fs_type": "ext4", "options": "rw"}]
        host = FakeHost(answers=[
            ("systemctl daemon-reload", (0, "", "")),
            ("systemctl show -p LoadState",
             (0, "LoadState=loaded\nFragmentPath=%s\n" % unit, "")),
            ("systemctl show -p DropInPaths", (0, "DropInPaths=\n", "")),
        ])
        with self.assertRaises(mg.MigrateError) as mismatch:
            mg.stage1_linux_fstab(
                str(root / "unused-fstab"), owned, host=host, layers=layers, extra_roots=runs,
                reader=lambda path: Path(path).read_text(encoding="utf-8"),
                authority_root=authority, document=document,
            )
        self.assertEqual(mismatch.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertTrue(dropin.exists())

    def test_dl50_native_refuses_missing_fragment_wrong_fragment_and_unloaded_units(self):
        root, layers, runs = self.make_layers()
        authority = self.make_root()
        unit = Path(layers[1]) / "srv-data.mount"
        unit.parent.mkdir(parents=True)
        unit.write_text("[Mount]\nWhat=/dev/x\nWhere=/srv/data\nOptions=rw\n", encoding="utf-8")
        dropin = Path(layers[1]) / "srv-data.mount.d" / "99-mega2-freeze.conf"
        owned = [{"source": "/dev/x", "mount_point": "/srv/data", "fs_type": "ext4", "options": "rw"}]
        for payload, label in (
            ("LoadState=loaded\nFragmentPath=\n", "fragment"),
            ("LoadState=loaded\nFragmentPath=%s\n" % dropin, "wrong fragment"),
        ):
            document = self.phase1_document()
            host = FakeHost(answers=[
                ("systemctl daemon-reload", (0, "", "")),
                ("systemctl show -p LoadState", (0, payload, "")),
                ("systemctl show -p DropInPaths", (0, "DropInPaths=%s\n" % dropin, "")),
            ])
            with self.assertRaises(mg.MigrateError) as ctx:
                mg.stage1_linux_fstab(
                    str(root / "unused-fstab"), owned, host=host, layers=layers, extra_roots=runs,
                    reader=lambda path: Path(path).read_text(encoding="utf-8"),
                    authority_root=authority, document=document,
                )
            self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE", label)
            if label == "fragment":
                self.assertIn("has no FragmentPath", ctx.exception.message)

    def test_dl50_darwin_stage1_refuses_a_running_vifs(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        fstab = Path(holder.name) / "fstab"
        fstab.write_text("UUID=OTHER /other apfs rw\n", encoding="utf-8")
        busy = FakeHost(answers=[
            ("ps -axo comm=", (0, "launchd\n", "")),
            ("pgrep -x vifs", (0, "vifs\n", "")),
        ])
        groups = [{"mount_point": "/srv/a", "volume_uuid": "AAA", "fs_type": "apfs", "options": "ro"}]
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.stage1_darwin_fstab(str(fstab), groups, host=busy, phase1_complete=True)
        self.assertEqual(ctx.exception.code, "FSTAB_LOCK_BUSY")
        self.assertEqual(fstab.read_text(encoding="utf-8"), "UUID=OTHER /other apfs rw\n")

    def test_dl50_deliver_stages_durably_clears_flags_before_stage1_runs(self):
        root = self.make_root()
        document = self.phase1_document()
        self.deliver_ok(root, document)
        persisted = json.loads(mg.freeze_state_path(root).read_text(encoding="utf-8"))
        self.assertTrue(persisted["stage2"]["complete"])
        document["stage"] = "phase1"
        seen = {}

        def stage1():
            seen.update(json.loads(mg.freeze_state_path(root).read_text(encoding="utf-8")))
            return {"ok": True}

        result = mg.deliver_stages(
            authority_root=root, document=document,
            stage1=stage1, stage2=lambda: stage2_evidence(document),
        )
        self.assertTrue(result["ok"])
        self.assertEqual(seen["stage"], "stage1")
        self.assertFalse(seen["stage1"]["complete"])
        self.assertFalse(seen["stage2"]["complete"])

    def test_dl50_full_fsync_and_persistent_layer_filter(self):
        class FakeFcntl:
            F_FULLFSYNC = 51

            def __init__(self):
                self.calls = []

            def fcntl(self, fd, mode, *args):
                self.calls.append((fd, mode))

        fake = FakeFcntl()
        mg.full_fsync(7, fcntl_module=fake)
        self.assertEqual(fake.calls, [(7, 51)])

        class NoFullFsync:
            def fcntl(self, fd, mode, *args):
                raise AssertionError("must not call fcntl without F_FULLFSYNC")

        called = []
        real_fsync = mg.os.fsync
        try:
            mg.os.fsync = lambda fd: called.append(fd)
            mg.full_fsync(9, fcntl_module=NoFullFsync())
        finally:
            mg.os.fsync = real_fsync
        self.assertEqual(called, [9])

        self.assertEqual(
            pp.persistent_layers_only(["/run/systemd/system", "/etc/systemd/system"]),
            ("/etc/systemd/system",),
        )
        self.assertEqual(pp.persistent_layers_only(["/run/systemd/system.control"]), ())
