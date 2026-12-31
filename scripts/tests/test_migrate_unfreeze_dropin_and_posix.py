"""DL-92: unconditional fsync five-state dropin_unfreeze_phase, remount,rw and reverse POSIX/rename restore."""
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
from deploy_local.py import compose_gen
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


class UnfreezeDropinAndPosixTests(TempRootMixin, unittest.TestCase):
    """DL-92: the five-state drop-in phase, remount,rw and the reverse restore."""

    def fixture(self, created_by_mega2=True, written_by_mega2=True):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        root = Path(holder.name)
        authority = root / "authority"
        authority.mkdir()
        os.chmod(authority, 0o700)
        systemd_dir = root / "etc/systemd/system"
        dropin_dir = systemd_dir / "srv-data.mount.d"
        dropin_dir.mkdir(parents=True)
        dropin = dropin_dir / "99-mega2-freeze.conf"
        dropin.write_text("[Mount]\nOptions=ro\n", encoding="utf-8")
        document = self.document(authority)
        document["systemd"] = {
            "unit_name": "srv-data.mount",
            "dropin_path": str(dropin),
            "dropin_dir": str(dropin_dir),
            "systemd_dir": str(systemd_dir),
            "frozen_unit_sha256": mg.file_digest(dropin),
            "dropin_written_by_mega2": written_by_mega2,
            "dropin_dir_created_by_mega2": created_by_mega2,
            "dropin_unfreeze_phase": "frozen",
        }
        mg.write_pre_freeze_state(authority, document)
        host = FakeHost(answers=[
            ("systemctl show -p DropInPaths", (0, "DropInPaths=\n", "")),
            ("systemctl daemon-reload", (0, "", "")),
        ])
        return {"root": root, "authority": authority, "systemd_dir": systemd_dir,
                "dropin_dir": dropin_dir, "dropin": dropin, "document": document, "host": host}

    def document(self, authority):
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
        return mg.build_pre_freeze_state(
            tx_id="tx-1", project="mega2", freeze_seq=7,
            services={"mega2": mg.absent_service_tuple("mega2")}, freeze_manifest=manifest,
        )

    def run_cleanup(self, fixture, **overrides):
        kwargs = {
            "dropin_path": str(fixture["dropin"]),
            "dropin_dir": str(fixture["dropin_dir"]),
            "frozen_unit_sha256": fixture["document"]["systemd"]["frozen_unit_sha256"],
            "dropin_written_by_mega2": fixture["document"]["systemd"]["dropin_written_by_mega2"],
            "dropin_dir_created_by_mega2": fixture["document"]["systemd"]["dropin_dir_created_by_mega2"],
            "systemd_dir": str(fixture["systemd_dir"]),
            "host": fixture["host"],
        }
        kwargs.update(overrides)
        return mg.cleanup_freeze_dropin(str(fixture["authority"]), fixture["document"], **kwargs)

    def test_dl92_dropin_phase_advances_through_five_persisted_states(self):
        fixture = self.fixture()
        phases = []
        # The freeze journal is persisted by `_sync_freeze_state_durable` (the
        # pending-marker protocol), not by the deployment-manifest writer.
        original = mg._sync_freeze_state_durable

        def recording(path, document, **kwargs):
            phase = (document.get("systemd") or {}).get("dropin_unfreeze_phase")
            phases.append((phase, fixture["dropin"].exists()))
            return original(path, document, **kwargs)

        with mock.patch.object(mg, "_sync_freeze_state_durable", recording):
            result = self.run_cleanup(fixture)
        self.assertEqual([item[0] for item in phases], ["unlinking", "unlinked", "dir_synced", "reloaded"])
        self.assertTrue(phases[0][1])
        self.assertFalse(phases[1][1])
        self.assertEqual(result["phase"], "reloaded")
        self.assertFalse(fixture["dropin"].exists())
        self.assertFalse(fixture["dropin_dir"].exists())
        persisted = json.loads(mg.freeze_state_path(fixture["authority"]).read_text(encoding="utf-8"))
        self.assertEqual(persisted["systemd"]["dropin_unfreeze_phase"], "reloaded")
        self.assertEqual(persisted["schema"], mg.FREEZE_STATE_SCHEMA)
        self.assertEqual(stat.S_IMODE(os.stat(mg.freeze_state_path(fixture["authority"])).st_mode), 0o600)
        self.assertEqual(
            [path.name for path in fixture["authority"].iterdir() if path.name.endswith(".tmp") or "pending" in path.name],
            [],
        )
        self.assertEqual(mg.DROPIN_UNFREEZE_PHASES, ("frozen", "unlinking", "unlinked", "dir_synced", "reloaded"))

    def test_dl92_unlink_path_fsyncs_the_parent_directory_unconditionally(self):
        fixture = self.fixture()
        synced = []
        result = self.run_cleanup(fixture, fsync_dir=lambda directory: synced.append(str(directory)))
        self.assertEqual(synced, [str(fixture["dropin_dir"]), str(fixture["systemd_dir"])])
        self.assertFalse(fixture["dropin"].exists())
        self.assertTrue(result["removed"])
        second = self.fixture(written_by_mega2=False)
        second["dropin"].unlink()
        synced_again = []
        result = self.run_cleanup(second, fsync_dir=lambda directory: synced_again.append(str(directory)))
        self.assertEqual(synced_again, [str(second["systemd_dir"])])
        self.assertEqual(result["phase"], "reloaded")

    def test_dl92_dropin_sha_mismatch_refuses_with_unit_dropin_conflict(self):
        fixture = self.fixture()
        fixture["dropin"].write_text("[Mount]\nOptions=rw\n", encoding="utf-8")
        before = fixture["dropin"].read_text(encoding="utf-8")
        with self.assertRaises(mg.MigrateError) as ctx:
            self.run_cleanup(fixture)
        self.assertEqual(ctx.exception.code, "UNIT_DROPIN_CONFLICT")
        self.assertEqual(fixture["dropin"].read_text(encoding="utf-8"), before)
        self.assertFalse(fixture["host"].argvs())

    def test_dl92_remount_rw_restores_posix_bits_and_reverse_renames(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        root = Path(holder.name)
        mount = root / "mp"
        mount.mkdir()
        host = FakeHost(answers=[("mount -o remount,rw", (0, "", "")), ("/sbin/mount", (0, "", ""))])
        proof = mg.remount_group_rw(str(mount), host=host, statvfs=lambda path: VfsFlag(0))
        self.assertFalse(proof["st_rdonly"])
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.remount_group_rw(str(mount), host=host, statvfs=lambda path: VfsFlag(os.ST_RDONLY))
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        frozen = mount / ".mega2-frozen-tx-1-data"
        (frozen / "nested").mkdir(parents=True)
        payload = frozen / "nested" / "file.txt"
        payload.write_text("payload\n", encoding="utf-8")
        marker = frozen / ".mega2-owner-mega2"
        marker.write_text("owner\n", encoding="utf-8")
        modes = mg.capture_tree_modes(frozen)
        mg.seal_frozen_groups([{"frozen": str(frozen)}])
        self.assertEqual(stat.S_IMODE(os.stat(frozen).st_mode) & 0o222, 0)
        applied = mg.restore_posix_modes(str(frozen), modes)
        self.assertEqual(applied["applied"], len(modes))
        self.assertEqual(stat.S_IMODE(os.lstat(frozen).st_mode), modes["."])
        self.assertEqual(stat.S_IMODE(os.lstat(payload).st_mode), modes["nested/file.txt"])
        second = mount / ".mega2-frozen-tx-1-rustfs"
        second.mkdir()
        (second / ".mega2-owner-mega2").write_text("owner\n", encoding="utf-8")
        renamed = [
            {"src": str(mount / "data"), "frozen": str(frozen)},
            {"src": str(mount / "rustfs"), "frozen": str(second)},
        ]
        result = mg.restore_frozen_renames(renamed)
        self.assertEqual([entry["src"] for entry in result["restored"]],
                         [str(mount / "rustfs"), str(mount / "data")])
        self.assertTrue((mount / "data" / ".mega2-owner-mega2").is_file())
        self.assertTrue((mount / "rustfs" / ".mega2-owner-mega2").is_file())
        self.assertFalse(frozen.exists())
        self.assertEqual(result["restored"][1]["owner_markers"], [".mega2-owner-mega2"])
        self.assertEqual((mount / "data" / ".mega2-owner-mega2").read_text(encoding="utf-8"), "owner\n")

    def test_dl92_fake_host_refuses_an_unanswered_command(self):
        host = FakeHost()
        rc, _out, err = host.run(["uname", "-s"])
        self.assertEqual(rc, 1)
        self.assertIn("unsupported host command", err)
        fixture = self.fixture()
        fixture["host"] = FakeHost()
        with self.assertRaises(mg.MigrateError) as ctx:
            self.run_cleanup(fixture)
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertFalse(fixture["dropin"].exists())

    def test_dl92_unlinking_resume_fsyncs_the_dropin_parent(self):
        fixture = self.fixture()
        fixture["dropin"].unlink()
        fixture["document"]["systemd"]["dropin_unfreeze_phase"] = "unlinking"
        mg.write_pre_freeze_state(fixture["authority"], fixture["document"])
        synced = []
        result = self.run_cleanup(fixture, fsync_dir=lambda directory: synced.append(str(directory)))
        self.assertEqual(synced[0], str(fixture["dropin_dir"]))
        self.assertIn(str(fixture["systemd_dir"]), synced)
        self.assertEqual(result["phase"], "reloaded")
        # A directory that vanished cannot prove the unlink is on disk.
        fixture = self.fixture()
        fixture["dropin"].unlink()
        fixture["dropin_dir"].rmdir()
        fixture["document"]["systemd"]["dropin_unfreeze_phase"] = "unlinking"
        mg.write_pre_freeze_state(fixture["authority"], fixture["document"])
        synced = []
        with self.assertRaises(mg.MigrateError) as ctx:
            self.run_cleanup(fixture, fsync_dir=lambda directory: synced.append(str(directory)))
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertEqual(synced, [])
        disk = json.loads(mg.freeze_state_path(fixture["authority"]).read_text(encoding="utf-8"))
        self.assertEqual(disk["systemd"]["dropin_unfreeze_phase"], "unlinking")

    def test_dl92_missing_sha_and_second_sha_check_refuse(self):
        fixture = self.fixture()
        fixture["dropin"].write_text("[Mount]\nOptions=rw\n", encoding="utf-8")
        fixture["document"]["systemd"]["frozen_unit_sha256"] = ""
        mg.write_pre_freeze_state(fixture["authority"], fixture["document"])
        with self.assertRaises(mg.MigrateError) as ctx:
            self.run_cleanup(fixture, frozen_unit_sha256=None)
        self.assertEqual(ctx.exception.code, "UNIT_DROPIN_CONFLICT")
        self.assertTrue(fixture["dropin"].is_file())
        fixture = self.fixture()
        fixture["document"]["systemd"]["dropin_unfreeze_phase"] = "unlinking"
        mg.write_pre_freeze_state(fixture["authority"], fixture["document"])
        fixture["dropin"].write_text("[Mount]\nOptions=rw\n", encoding="utf-8")
        with self.assertRaises(mg.MigrateError) as ctx:
            self.run_cleanup(fixture)
        self.assertEqual(ctx.exception.code, "UNIT_DROPIN_CONFLICT")
        self.assertTrue(fixture["dropin"].is_file())

    def test_dl92_missing_and_reappearing_dropin_refuse(self):
        fixture = self.fixture()
        fixture["dropin"].unlink()
        with self.assertRaises(mg.MigrateError) as ctx:
            self.run_cleanup(fixture)
        self.assertEqual(ctx.exception.code, "UNIT_DROPIN_CONFLICT")
        fixture = self.fixture()
        fixture["document"]["systemd"]["dropin_unfreeze_phase"] = "unlinked"
        mg.write_pre_freeze_state(fixture["authority"], fixture["document"])
        with self.assertRaises(mg.MigrateError) as ctx:
            self.run_cleanup(fixture)
        self.assertEqual(ctx.exception.code, "UNIT_DROPIN_CONFLICT")
        self.assertTrue(fixture["dropin"].is_file())

    def test_dl92_unknown_and_backward_phase_refuse(self):
        fixture = self.fixture()
        fixture["document"]["systemd"]["dropin_unfreeze_phase"] = "bogus"
        mg.write_pre_freeze_state(fixture["authority"], fixture["document"])
        with self.assertRaises(mg.MigrateError) as ctx:
            self.run_cleanup(fixture)
        self.assertEqual(ctx.exception.code, "UNIT_DROPIN_CONFLICT")
        self.assertTrue(fixture["dropin"].is_file())
        fixture = self.fixture()
        mg.advance_dropin_phase(str(fixture["authority"]), fixture["document"], "unlinking")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.advance_dropin_phase(str(fixture["authority"]), fixture["document"], "frozen")
        self.assertEqual(ctx.exception.code, "UNIT_DROPIN_CONFLICT")

    def test_dl92_failed_journal_write_does_not_unlink(self):
        fixture = self.fixture()

        def fail_once(path, document, **kwargs):
            raise OSError("write failed")

        with mock.patch.object(mg, "_sync_freeze_state_durable", fail_once):
            with self.assertRaises(OSError):
                self.run_cleanup(fixture)
        self.assertTrue(fixture["dropin"].is_file())
        disk = json.loads(mg.freeze_state_path(fixture["authority"]).read_text(encoding="utf-8"))
        self.assertEqual(disk["systemd"]["dropin_unfreeze_phase"], "frozen")
        result = self.run_cleanup(fixture)
        self.assertEqual(result["phase"], "reloaded")
        self.assertFalse(fixture["dropin"].exists())

    def test_dl92_second_group_is_not_skipped_by_the_first_journal(self):
        first = self.fixture()
        self.run_cleanup(first)
        second_dir = first["systemd_dir"] / "srv-rustfs.mount.d"
        second_dir.mkdir()
        second_dropin = second_dir / "99-mega2-freeze.conf"
        second_dropin.write_text("[Mount]\nOptions=ro\n", encoding="utf-8")
        result = mg.cleanup_freeze_dropin(
            str(first["authority"]),
            first["document"],
            dropin_path=str(second_dropin),
            dropin_dir=str(second_dir),
            frozen_unit_sha256=mg.file_digest(second_dropin),
            dropin_written_by_mega2=True,
            dropin_dir_created_by_mega2=True,
            systemd_dir=str(first["systemd_dir"]),
            host=first["host"],
            unit_name="srv-rustfs.mount",
        )
        self.assertEqual(result["phase"], "reloaded")
        self.assertFalse(second_dropin.exists())
        self.assertTrue(result["removed"])

    def test_dl92_mismatched_fsync_directory_refuses_before_unlink(self):
        fixture = self.fixture()
        absent = fixture["root"] / "absent"
        with self.assertRaises(mg.MigrateError) as ctx:
            self.run_cleanup(fixture, dropin_dir=str(absent))
        self.assertEqual(ctx.exception.code, "UNIT_DROPIN_CONFLICT")
        self.assertTrue(fixture["dropin"].is_file())

    def test_dl92_failed_show_does_not_commit_reloaded(self):
        fixture = self.fixture()
        fixture["host"] = FakeHost(answers=[("systemctl daemon-reload", (0, "", ""))])
        with self.assertRaises(mg.MigrateError) as ctx:
            self.run_cleanup(fixture)
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        disk = json.loads(mg.freeze_state_path(fixture["authority"]).read_text(encoding="utf-8"))
        self.assertEqual(disk["systemd"]["dropin_unfreeze_phase"], "dir_synced")

    def test_dl92_remount_refuses_nonzero_status_and_darwin_uses_rw(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        mount = Path(holder.name)
        host = FakeHost(answers=[("remount,rw", (1, "", "busy")), ("/sbin/mount", (0, "", ""))])
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.remount_group_rw(str(mount), host=host, statvfs=lambda path: VfsFlag(0))
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        darwin = FakeHost(answers=[("/sbin/mount", (0, "", ""))])
        proof = mg.remount_group_rw(str(mount), system="Darwin", host=darwin, statvfs=lambda path: VfsFlag(0))
        self.assertEqual(proof["argv"], ["/sbin/mount", "-u", "-o", "rw", str(mount)])
        self.assertNotIn("rdonly", " ".join(darwin.argvs()))

    def test_dl92_posix_restore_skips_symlinks_and_keeps_varied_modes(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        root = Path(holder.name) / "frozen"
        root.mkdir()
        secret = root / "a_secret"
        secret.write_text("secret\n", encoding="utf-8")
        os.chmod(secret, 0o600)
        group = root / "group.txt"
        group.write_text("group\n", encoding="utf-8")
        os.chmod(group, 0o640)
        nested = root / "nested"
        nested.mkdir()
        os.chmod(nested, 0o750)
        outside = Path(holder.name) / "outside"
        outside.write_text("outside\n", encoding="utf-8")
        os.chmod(outside, 0o600)
        (root / "z_link").symlink_to(secret)
        (root / "ext").symlink_to(outside)
        modes = mg.capture_tree_modes(root)
        mg.seal_frozen_groups([{"frozen": str(root)}])
        self.assertEqual(stat.S_IMODE(os.lstat(secret).st_mode), 0o400)
        self.assertEqual(stat.S_IMODE(os.lstat(outside).st_mode), 0o600)
        mg.restore_posix_modes(str(root), modes)
        self.assertEqual(stat.S_IMODE(os.lstat(secret).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.lstat(group).st_mode), 0o640)
        self.assertEqual(stat.S_IMODE(os.lstat(nested).st_mode), 0o750)
        self.assertEqual(stat.S_IMODE(os.lstat(outside).st_mode), 0o600)
        secret.unlink()
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.restore_posix_modes(str(root), modes)
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")

    def test_dl92_reverse_rename_resumes_and_requires_recorded_markers(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        mount = Path(holder.name) / "mp"
        mount.mkdir()
        frozen = mount / ".mega2-frozen-tx-1-data"
        frozen.mkdir()
        (frozen / ".mega2-owner-mega2").write_text("owner\n", encoding="utf-8")
        second = mount / ".mega2-frozen-tx-1-rustfs"
        second.mkdir()
        (second / ".mega2-owner-mega2").write_text("owner\n", encoding="utf-8")
        renamed = [
            {"src": str(mount / "data"), "frozen": str(frozen), "owner_markers": [".mega2-owner-mega2"]},
            {"src": str(mount / "rustfs"), "frozen": str(second), "owner_markers": [".mega2-owner-mega2"]},
        ]
        (mount / "data").mkdir()
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.restore_frozen_renames(renamed)
        self.assertEqual(ctx.exception.code, "UNFREEZE_RENAME_COLLISION")
        self.assertTrue(frozen.exists())
        (mount / "data").rmdir()
        os.rename(second, mount / "rustfs")
        result = mg.restore_frozen_renames(renamed)
        self.assertEqual([entry["src"] for entry in result["restored"]], [str(mount / "rustfs"), str(mount / "data")])
        self.assertTrue(result["restored"][0]["resumed"])
        self.assertTrue((mount / "data" / ".mega2-owner-mega2").is_file())
        missing = mount / ".mega2-frozen-tx-1-missing"
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.restore_frozen_renames([{"src": str(mount / "gone"), "frozen": str(missing)}])
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        marked = mount / ".mega2-frozen-tx-1-marked"
        marked.mkdir()
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.restore_frozen_renames([{
                "src": str(mount / "marked"),
                "frozen": str(marked),
                "owner_markers": [".mega2-owner-mega2"],
            }])
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertTrue(marked.exists())

    def test_dl92_group_driver_stops_before_chmod_when_remount_fails(self):
        fixture = self.fixture()
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        frozen = Path(holder.name) / ".mega2-frozen-tx-1-data"
        frozen.mkdir()
        payload = frozen / "file.txt"
        payload.write_text("payload\n", encoding="utf-8")
        os.chmod(payload, 0o600)
        modes = mg.capture_tree_modes(frozen)
        mg.seal_frozen_groups([{"frozen": str(frozen)}])
        sealed = stat.S_IMODE(os.lstat(payload).st_mode)
        host = FakeHost(answers=[
            ("systemctl show -p DropInPaths", (0, "DropInPaths=\n", "")),
            ("systemctl daemon-reload", (0, "", "")),
            ("remount,rw", (1, "", "busy")),
        ])
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.restore_unfrozen_mount_group(
                str(fixture["authority"]),
                fixture["document"],
                {
                    "mount_point": str(Path(holder.name)),
                    "dropin_path": str(fixture["dropin"]),
                    "dropin_dir": str(fixture["dropin_dir"]),
                    "frozen_unit_sha256": fixture["document"]["systemd"]["frozen_unit_sha256"],
                    "dropin_dir_created_by_mega2": True,
                    "systemd_dir": str(fixture["systemd_dir"]),
                    "unit_name": "srv-data.mount",
                    "modes": {str(frozen): modes},
                    "renamed": [{"src": str(Path(holder.name) / "data"), "frozen": str(frozen)}],
                },
                host=host,
                statvfs=lambda path: VfsFlag(0),
            )
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertEqual(stat.S_IMODE(os.lstat(payload).st_mode), sealed)
        self.assertTrue(frozen.exists())

    def test_dl92_pending_journal_sync_blocks_unlink_until_durable(self):
        fixture = self.fixture()

        def failing(directory):
            raise OSError("dir sync failed")

        with self.assertRaises(mg.MigrateError) as first:
            self.run_cleanup(fixture, dir_sync=failing)
        self.assertEqual(first.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertTrue(fixture["dropin"].is_file())
        with self.assertRaises(mg.MigrateError) as second:
            self.run_cleanup(fixture, dir_sync=failing)
        self.assertEqual(second.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertTrue(fixture["dropin"].is_file())
        result = self.run_cleanup(fixture)
        self.assertEqual(result["phase"], "reloaded")
        self.assertFalse(fixture["dropin"].exists())

    def test_dl92_unseen_unit_starts_frozen_and_reloaded_refuses_a_reappearing_rule(self):
        fixture = self.fixture()
        recorded = fixture["document"]["systemd"]["frozen_unit_sha256"]
        fixture["document"]["systemd"] = {}
        mg.write_pre_freeze_state(fixture["authority"], fixture["document"])
        first = mg.cleanup_freeze_dropin(
            str(fixture["authority"]),
            fixture["document"],
            dropin_path=str(fixture["dropin"]),
            dropin_dir=str(fixture["dropin_dir"]),
            frozen_unit_sha256=recorded,
            dropin_written_by_mega2=True,
            dropin_dir_created_by_mega2=True,
            systemd_dir=str(fixture["systemd_dir"]),
            host=fixture["host"],
            unit_name="srv-data.mount",
        )
        self.assertEqual(first["phase"], "reloaded")
        second_dir = fixture["systemd_dir"] / "srv-rustfs.mount.d"
        second_dir.mkdir()
        second_dropin = second_dir / "99-mega2-freeze.conf"
        second_dropin.write_text("[Mount]\nOptions=ro\n", encoding="utf-8")
        second = mg.cleanup_freeze_dropin(
            str(fixture["authority"]),
            fixture["document"],
            dropin_path=str(second_dropin),
            dropin_dir=str(second_dir),
            frozen_unit_sha256=mg.file_digest(second_dropin),
            dropin_written_by_mega2=True,
            dropin_dir_created_by_mega2=True,
            systemd_dir=str(fixture["systemd_dir"]),
            host=fixture["host"],
            unit_name="srv-rustfs.mount",
        )
        self.assertEqual(second["phase"], "reloaded")
        self.assertFalse(second_dropin.exists())
        fixture["dropin_dir"].mkdir(parents=True, exist_ok=True)
        fixture["dropin"].write_text("[Mount]\nOptions=ro\n", encoding="utf-8")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.cleanup_freeze_dropin(
                str(fixture["authority"]),
                fixture["document"],
                dropin_path=str(fixture["dropin"]),
                dropin_dir=str(fixture["dropin_dir"]),
                frozen_unit_sha256=recorded,
                dropin_written_by_mega2=True,
                dropin_dir_created_by_mega2=True,
                systemd_dir=str(fixture["systemd_dir"]),
                host=fixture["host"],
                unit_name="srv-data.mount",
            )
        self.assertEqual(ctx.exception.code, "UNIT_DROPIN_CONFLICT")
        self.assertTrue(fixture["dropin"].is_file())

    def test_dl92_caller_sha_cannot_replace_the_durable_freeze_digest(self):
        fixture = self.fixture()
        recorded = fixture["document"]["systemd"]["frozen_unit_sha256"]
        fixture["dropin"].write_text("[Mount]\nOptions=rw\n", encoding="utf-8")
        changed = mg.file_digest(fixture["dropin"])
        self.assertNotEqual(recorded, changed)
        with self.assertRaises(mg.MigrateError) as ctx:
            self.run_cleanup(fixture, frozen_unit_sha256=changed)
        self.assertEqual(ctx.exception.code, "UNIT_DROPIN_CONFLICT")
        self.assertTrue(fixture["dropin"].is_file())
        disk = json.loads(mg.freeze_state_path(fixture["authority"]).read_text(encoding="utf-8"))
        self.assertEqual(disk["systemd"]["frozen_unit_sha256"], recorded)

    def test_dl92_group_driver_resumes_a_partial_reverse_rename(self):
        fixture = self.fixture()
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        mount = Path(holder.name)
        frozen = mount / ".mega2-frozen-tx-1-data"
        frozen.mkdir()
        payload = frozen / "file.txt"
        payload.write_text("payload\n", encoding="utf-8")
        os.chmod(payload, 0o600)
        second = mount / ".mega2-frozen-tx-1-rustfs"
        second.mkdir()
        (second / "blob").write_text("blob\n", encoding="utf-8")
        modes = {
            str(frozen): mg.capture_tree_modes(frozen),
            str(second): mg.capture_tree_modes(second),
        }
        mg.seal_frozen_groups([{"frozen": str(frozen)}, {"frozen": str(second)}])
        os.rename(second, mount / "rustfs")
        host = FakeHost(answers=[
            ("systemctl show -p DropInPaths", (0, "DropInPaths=\n", "")),
            ("systemctl daemon-reload", (0, "", "")),
            ("remount,rw", (0, "", "")),
        ])
        steps = mg.restore_unfrozen_mount_group(
            str(fixture["authority"]),
            fixture["document"],
            {
                "mount_point": str(mount),
                "dropin_path": str(fixture["dropin"]),
                "dropin_dir": str(fixture["dropin_dir"]),
                "frozen_unit_sha256": fixture["document"]["systemd"]["frozen_unit_sha256"],
                "dropin_dir_created_by_mega2": True,
                "systemd_dir": str(fixture["systemd_dir"]),
                "unit_name": "srv-data.mount",
                "modes": modes,
                "renamed": [
                    {"src": str(mount / "data"), "frozen": str(frozen)},
                    {"src": str(mount / "rustfs"), "frozen": str(second)},
                ],
            },
            host=host,
            statvfs=lambda path: VfsFlag(0),
        )
        self.assertEqual(steps["dropin"]["phase"], "reloaded")
        self.assertFalse(steps["remount"]["st_rdonly"])
        self.assertTrue((mount / "data" / "file.txt").is_file())
        self.assertTrue((mount / "rustfs" / "blob").is_file())
        self.assertEqual(stat.S_IMODE(os.lstat(mount / "data" / "file.txt").st_mode), 0o600)
        self.assertFalse(frozen.exists())
        self.assertFalse(second.exists())

    def test_dl92_group_driver_success_path_restores_modes_and_renames(self):
        fixture = self.fixture()
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        mount = Path(holder.name)
        frozen = mount / ".mega2-frozen-tx-1-data"
        frozen.mkdir()
        payload = frozen / "file.txt"
        payload.write_text("payload\n", encoding="utf-8")
        os.chmod(payload, 0o640)
        modes = mg.capture_tree_modes(frozen)
        mg.seal_frozen_groups([{"frozen": str(frozen)}])
        host = FakeHost(answers=[
            ("systemctl show -p DropInPaths", (0, "DropInPaths=\n", "")),
            ("systemctl daemon-reload", (0, "", "")),
            ("remount,rw", (0, "", "")),
        ])
        steps = mg.restore_unfrozen_mount_group(
            str(fixture["authority"]),
            fixture["document"],
            {
                "mount_point": str(mount),
                "dropin_path": str(fixture["dropin"]),
                "dropin_dir": str(fixture["dropin_dir"]),
                "frozen_unit_sha256": fixture["document"]["systemd"]["frozen_unit_sha256"],
                "dropin_dir_created_by_mega2": True,
                "systemd_dir": str(fixture["systemd_dir"]),
                "unit_name": "srv-data.mount",
                "modes": {str(frozen): modes},
                "renamed": [{"src": str(mount / "data"), "frozen": str(frozen)}],
            },
            host=host,
            statvfs=lambda path: VfsFlag(0),
        )
        self.assertEqual(steps["dropin"]["phase"], "reloaded")
        self.assertFalse(fixture["dropin"].exists())
        self.assertTrue((mount / "data" / "file.txt").is_file())
        self.assertEqual(stat.S_IMODE(os.lstat(mount / "data" / "file.txt").st_mode), 0o640)
        self.assertFalse(frozen.exists())
        self.assertEqual(steps["rename"]["restored"][0]["src"], str(mount / "data"))

    def test_dl92_parent_fsync_follows_unlink_and_reloads_disk_state(self):
        fixture = self.fixture()
        order = []
        real_unlink = os.unlink

        def tracking_unlink(path):
            order.append(("unlink", fixture["dropin"].exists()))
            return real_unlink(path)

        def tracking_fsync(directory):
            order.append(("fsync", str(directory), fixture["dropin"].exists()))

        fixture["document"]["systemd"]["dropin_unfreeze_phase"] = "reloaded"
        with mock.patch.object(mg.os, "unlink", side_effect=tracking_unlink):
            result = self.run_cleanup(fixture, fsync_dir=tracking_fsync)
        self.assertEqual(result["phase"], "reloaded")
        self.assertFalse(fixture["dropin"].exists())
        self.assertEqual(order[0][0], "unlink")
        self.assertTrue(order[0][1])
        parent_syncs = [item for item in order if item[0] == "fsync" and item[1] == str(fixture["dropin_dir"])]
        self.assertTrue(parent_syncs)
        self.assertFalse(parent_syncs[0][2])

    def test_dl92_daemon_reload_failure_and_listed_dropin_paths_refuse(self):
        fixture = self.fixture()
        fixture["host"] = FakeHost(answers=[("systemctl daemon-reload", (1, "", "reload failed"))])
        with self.assertRaises(mg.MigrateError) as ctx:
            self.run_cleanup(fixture)
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        disk = json.loads(mg.freeze_state_path(fixture["authority"]).read_text(encoding="utf-8"))
        self.assertEqual(disk["systemd"]["dropin_unfreeze_phase"], "dir_synced")
        fixture = self.fixture()
        fixture["host"] = FakeHost(answers=[
            ("systemctl daemon-reload", (0, "", "")),
            ("systemctl show -p DropInPaths", (0, "DropInPaths=%s\n" % fixture["dropin"], "")),
        ])
        with self.assertRaises(mg.MigrateError) as listed:
            self.run_cleanup(fixture)
        self.assertEqual(listed.exception.code, "UNIT_DROPIN_CONFLICT")
        disk = json.loads(mg.freeze_state_path(fixture["authority"]).read_text(encoding="utf-8"))
        self.assertEqual(disk["systemd"]["dropin_unfreeze_phase"], "dir_synced")

    def test_dl92_canonical_sibling_owner_marker_survives_reverse_rename(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        mount = Path(holder.name) / "mp"
        mount.mkdir()
        frozen = mount / ".mega2-frozen-tx-1-data"
        frozen.mkdir()
        marker = mount / ".mega2-owner-mega2-abcd.json"
        marker.write_text("owner\n", encoding="utf-8")
        result = mg.restore_frozen_renames([{
            "src": str(mount / "data"),
            "frozen": str(frozen),
            "owner_markers": [],
            "sibling_markers": [marker.name],
        }])
        self.assertTrue((mount / "data").is_dir())
        self.assertTrue(marker.is_file())
        self.assertEqual(result["restored"][0]["owner_markers"], [])
        self.assertEqual(marker.read_text(encoding="utf-8"), "owner\n")
        os.rename(mount / "data", frozen)
        marker.unlink()
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.restore_frozen_renames([{
                "src": str(mount / "data"), "frozen": str(frozen), "owner_markers": [], "sibling_markers": [marker.name],
            }])
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertTrue(frozen.is_dir())

    def test_dl92_freeze_and_unfreeze_agree_on_a_canonical_sibling_marker(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        mount = Path(holder.name) / "mp"
        for name in ("data", "rustfs"):
            (mount / name).mkdir(parents=True)
        (mount / "data" / ".mega2-owner-tx-1").write_text("inside\n", encoding="utf-8")
        markers = [Path(compose_gen.owner_marker_path(str(mount / name), role))
                   for name, role in (("data", "mega2"), ("rustfs", "rustfs"))]
        for marker in markers:
            marker.write_text("owner\n", encoding="utf-8")
        frozen = mg.freeze_phase1_renames({
            "mount_groups": {str(mount): ["data", "rustfs"]},
            "binds": [{"mount": str(mount), "src_path": str(mount / name)} for name in ("data", "rustfs")],
        }, "tx-1")["renamed"]
        self.assertEqual({Path(item["src"]).name: (item["owner_markers"], item["sibling_markers"]) for item in frozen}, {
            "data": ([".mega2-owner-tx-1"], [markers[0].name]), "rustfs": ([], [markers[1].name]),
        })
        result = mg.restore_frozen_renames(frozen)
        self.assertEqual(len(result["restored"]), 2)
        for name, marker in zip(("data", "rustfs"), markers):
            self.assertTrue((mount / name).is_dir())
            self.assertEqual(marker.read_text(encoding="utf-8"), "owner\n")


class DropinResidueTests(unittest.TestCase):
    """DL-145: parent fsync refusal and zero drop-in residue."""

    fixture = UnfreezeDropinAndPosixTests.fixture
    document = UnfreezeDropinAndPosixTests.document
    run_cleanup = UnfreezeDropinAndPosixTests.run_cleanup

    def test_dl145_parent_fsync_failure_refuses_storage_fence_unprovable(self):
        fixture = self.fixture()

        def failing_fsync(directory):
            raise OSError("fsync refused")

        with self.assertRaises(mg.MigrateError) as ctx:
            self.run_cleanup(fixture, fsync_dir=failing_fsync)
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        persisted = json.loads(mg.freeze_state_path(fixture["authority"]).read_text(encoding="utf-8"))
        self.assertEqual(persisted["systemd"]["dropin_unfreeze_phase"], "unlinking")
        self.assertFalse(persisted["systemd"].get("dropin_dir_fsynced"))
        self.assertFalse(fixture["host"].argvs())

    def test_dl145_upper_directory_fsync_failure_stays_unlinked(self):
        fixture = self.fixture()

        def failing_upper(directory):
            if str(directory) == str(fixture["systemd_dir"]):
                raise OSError("upper fsync refused")

        with self.assertRaises(mg.MigrateError) as ctx:
            self.run_cleanup(fixture, fsync_dir=failing_upper)
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        persisted = json.loads(mg.freeze_state_path(fixture["authority"]).read_text(encoding="utf-8"))
        self.assertEqual(persisted["systemd"]["dropin_unfreeze_phase"], "unlinked")
        self.assertFalse(fixture["host"].argvs())
        residue = mg.dropin_residue(
            persisted, str(fixture["dropin"]), str(fixture["dropin_dir"]),
            dropin_paths_on_host=[], dropin_dir_created_by_mega2=True, unit_name="srv-data.mount",
        )
        self.assertEqual(residue["unfsynced"], 1)
        result = self.run_cleanup(fixture)
        self.assertEqual(result["phase"], "reloaded")
        self.assertEqual(mg.dropin_residue_total(result["residue"]), 0)

    def test_dl145_dropin_removal_leaves_zero_residue(self):
        fixture = self.fixture()
        synced = []
        result = self.run_cleanup(fixture, fsync_dir=lambda directory: synced.append(str(directory)))
        self.assertEqual(result["phase"], "reloaded")
        self.assertFalse(fixture["dropin"].exists())
        self.assertFalse(fixture["dropin_dir"].exists())
        self.assertEqual(synced, [str(fixture["dropin_dir"]), str(fixture["systemd_dir"])])
        self.assertEqual(mg.dropin_residue_total(result["residue"]), 0)
        self.assertEqual(result["residue"], {"empty_dir": 0, "unfsynced": 0, "unreloaded": 0, "dropin_paths_left": 0})
        persisted = json.loads(mg.freeze_state_path(fixture["authority"]).read_text(encoding="utf-8"))
        self.assertTrue(persisted["systemd"]["dropin_dir_fsynced"])
        self.assertTrue(persisted["systemd"]["systemd_dir_fsynced"])
        reloads = [line for line in fixture["host"].argvs() if line == "systemctl daemon-reload"]
        self.assertEqual(len(reloads), 1)

    def test_dl145_retained_directories_are_not_empty_residue(self):
        fixture = self.fixture(created_by_mega2=False)
        result = self.run_cleanup(fixture)
        self.assertEqual(result["phase"], "reloaded")
        self.assertTrue(fixture["dropin_dir"].is_dir())
        self.assertEqual(result["residue"]["empty_dir"], 0)
        fixture = self.fixture()
        (fixture["dropin_dir"] / "10-admin.conf").write_text("[Mount]\n", encoding="utf-8")
        result = self.run_cleanup(fixture)
        self.assertEqual(result["phase"], "reloaded")
        self.assertTrue((fixture["dropin_dir"] / "10-admin.conf").is_file())
        self.assertEqual(result["residue"]["empty_dir"], 0)
        absent = self.fixture(written_by_mega2=False)
        absent["dropin"].unlink()
        result = self.run_cleanup(absent)
        self.assertEqual(result["phase"], "reloaded")
        self.assertEqual(mg.dropin_residue_total(result["residue"]), 0)

    def test_dl145_each_residue_counter_can_refuse(self):
        fixture = self.fixture()
        self.run_cleanup(fixture)
        document = json.loads(mg.freeze_state_path(fixture["authority"]).read_text(encoding="utf-8"))
        isolated = mg.dropin_residue(
            document, str(fixture["dropin"]), str(fixture["dropin_dir"]),
            dropin_paths_on_host=[str(fixture["dropin"])], unit_name="srv-data.mount",
        )
        self.assertEqual(isolated, {"empty_dir": 0, "unfsynced": 0, "unreloaded": 0, "dropin_paths_left": 1})
        with self.assertRaises(mg.MigrateError) as listed:
            mg.assert_dropin_residue_clear(
                document, str(fixture["dropin"]), str(fixture["dropin_dir"]),
                dropin_paths_on_host=[str(fixture["dropin"])], unit_name="srv-data.mount",
            )
        self.assertEqual(listed.exception.code, "UNIT_DROPIN_CONFLICT")
        fixture["dropin_dir"].mkdir()
        residue = mg.dropin_residue(
            document, str(fixture["dropin"]), str(fixture["dropin_dir"]),
            dropin_paths_on_host=[], unit_name="srv-data.mount",
        )
        self.assertEqual(residue["empty_dir"], 1)
        document["systemd"]["dropin_units"]["srv-data.mount\n%s" % fixture["dropin"]]["systemd_dir_fsynced"] = False
        residue = mg.dropin_residue(
            document, str(fixture["dropin"]), str(fixture["dropin_dir"]),
            dropin_paths_on_host=[], dropin_dir_created_by_mega2=False, unit_name="srv-data.mount",
        )
        self.assertEqual(residue["unfsynced"], 1)
        document["systemd"]["dropin_units"]["srv-data.mount\n%s" % fixture["dropin"]]["dropin_unfreeze_phase"] = "dir_synced"
        residue = mg.dropin_residue(
            document, str(fixture["dropin"]), str(fixture["dropin_dir"]),
            dropin_paths_on_host=[], dropin_dir_created_by_mega2=False, unit_name="srv-data.mount",
        )
        self.assertEqual(residue["unreloaded"], 1)
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.assert_dropin_residue_clear(
                document, str(fixture["dropin"]), str(fixture["dropin_dir"]),
                dropin_paths_on_host=[str(fixture["dropin"])],
                dropin_dir_created_by_mega2=False, unit_name="srv-data.mount",
            )
        self.assertEqual(ctx.exception.code, "UNIT_DROPIN_CONFLICT")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.dropin_residue(
                document, str(fixture["dropin"]), str(fixture["dropin_dir"]),
                dropin_paths_on_host=None,
            )
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")

    def test_dl145_failed_or_listed_dropin_paths_refuse(self):
        fixture = self.fixture()
        fixture["host"] = FakeHost(answers=[
            ("systemctl daemon-reload", (0, "", "")),
            ("systemctl show -p DropInPaths", (1, "", "Failed to connect to bus")),
        ])
        with self.assertRaises(mg.MigrateError) as ctx:
            self.run_cleanup(fixture)
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        disk = json.loads(mg.freeze_state_path(fixture["authority"]).read_text(encoding="utf-8"))
        self.assertEqual(disk["systemd"]["dropin_unfreeze_phase"], "dir_synced")
        fixture = self.fixture()
        fixture["host"] = FakeHost(answers=[
            ("systemctl daemon-reload", (0, "", "")),
            ("systemctl show -p DropInPaths", (0, "DropInPaths=%s\n" % fixture["dropin"], "")),
        ])
        with self.assertRaises(mg.MigrateError) as ctx:
            self.run_cleanup(fixture)
        self.assertEqual(ctx.exception.code, "UNIT_DROPIN_CONFLICT")
        disk = json.loads(mg.freeze_state_path(fixture["authority"]).read_text(encoding="utf-8"))
        self.assertEqual(disk["systemd"]["dropin_unfreeze_phase"], "dir_synced")

    def test_dl145_mismatched_systemd_dir_refuses_before_unlink(self):
        fixture = self.fixture()
        synced = []
        with self.assertRaises(mg.MigrateError) as ctx:
            self.run_cleanup(
                fixture,
                systemd_dir=str(fixture["authority"]),
                fsync_dir=lambda directory: synced.append(str(directory)),
            )
        self.assertEqual(ctx.exception.code, "UNIT_DROPIN_CONFLICT")
        self.assertTrue(fixture["dropin"].is_file())
        self.assertEqual(synced, [])
        self.assertFalse(fixture["host"].argvs())
        disk = json.loads(mg.freeze_state_path(fixture["authority"]).read_text(encoding="utf-8"))
        self.assertEqual(disk["systemd"]["dropin_unfreeze_phase"], "frozen")

    def test_dl145_reloaded_resume_requeries_dropin_paths(self):
        fixture = self.fixture()
        result = self.run_cleanup(fixture)
        self.assertEqual(result["phase"], "reloaded")
        self.assertEqual(mg.dropin_residue_total(result["residue"]), 0)
        fixture["host"] = FakeHost(answers=[
            ("systemctl show -p DropInPaths", (0, "DropInPaths=%s\n" % fixture["dropin"], "")),
        ])
        with self.assertRaises(mg.MigrateError) as listed:
            self.run_cleanup(fixture)
        self.assertEqual(listed.exception.code, "UNIT_DROPIN_CONFLICT")
        self.assertTrue(any("DropInPaths" in line for line in fixture["host"].argvs()))
        fixture["host"] = FakeHost(answers=[
            ("systemctl show -p DropInPaths", (1, "", "show failed")),
        ])
        with self.assertRaises(mg.MigrateError) as failed:
            self.run_cleanup(fixture)
        self.assertEqual(failed.exception.code, "STORAGE_FENCE_UNPROVABLE")
        with self.assertRaises(mg.MigrateError) as missing:
            self.run_cleanup(fixture, host=None)
        self.assertEqual(missing.exception.code, "STORAGE_FENCE_UNPROVABLE")
        fixture["dropin_dir"].mkdir()
        fixture["host"] = FakeHost(answers=[
            ("systemctl show -p DropInPaths", (0, "DropInPaths=\n", "")),
        ])
        with self.assertRaises(mg.MigrateError) as empty:
            self.run_cleanup(fixture)
        self.assertEqual(empty.exception.code, "UNIT_DROPIN_CONFLICT")

    def test_dl145_ambiguous_dropin_paths_refuse(self):
        fixture = self.fixture()
        fixture["host"] = FakeHost(answers=[
            ("systemctl daemon-reload", (0, "", "")),
            ("systemctl show -p DropInPaths", (0, "DropInPaths=\nDropInPaths=%s\n" % fixture["dropin"], "")),
        ])
        with self.assertRaises(mg.MigrateError) as ctx:
            self.run_cleanup(fixture)
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        disk = json.loads(mg.freeze_state_path(fixture["authority"]).read_text(encoding="utf-8"))
        self.assertEqual(disk["systemd"]["dropin_unfreeze_phase"], "dir_synced")
        fixture = self.fixture()
        self.run_cleanup(fixture)
        fixture["host"] = FakeHost(answers=[
            ("systemctl show -p DropInPaths", (0, "DropInPaths=\nDropInPaths=%s\n" % fixture["dropin"], "")),
        ])
        with self.assertRaises(mg.MigrateError) as resumed:
            self.run_cleanup(fixture)
        self.assertEqual(resumed.exception.code, "STORAGE_FENCE_UNPROVABLE")

    def test_dl145_disk_round_trip_keeps_empty_directory_ownership(self):
        fixture = self.fixture()
        self.run_cleanup(fixture)
        fixture["dropin_dir"].mkdir()
        document = json.loads(mg.freeze_state_path(fixture["authority"]).read_text(encoding="utf-8"))
        key = "srv-data.mount\n%s" % fixture["dropin"]
        self.assertTrue(document["systemd"]["dropin_units"][key]["dropin_dir_created_by_mega2"])
        residue = mg.dropin_residue(
            document, str(fixture["dropin"]), str(fixture["dropin_dir"]),
            dropin_paths_on_host=[], unit_name="srv-data.mount",
        )
        self.assertEqual(residue["empty_dir"], 1)
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.assert_dropin_residue_clear(
                document, str(fixture["dropin"]), str(fixture["dropin_dir"]),
                dropin_paths_on_host=[], unit_name="srv-data.mount",
            )
        self.assertEqual(ctx.exception.code, "UNIT_DROPIN_CONFLICT")


class MigrateCliEntryTests(unittest.TestCase):
    """GC-06: migrate helpers are reached from the real installer CLI (post-127: every gate open)."""

    def _bundle(self, *argv):
        script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        return subprocess.run(
            [str(script), *argv], capture_output=True, text=True, check=False,
        )

    def _assert_open_export(self):
        proc = self._bundle("migrate", "export", "--intent=cutover")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("CUTOVER_BUNDLE_REQUIRED", proc.stderr)
        self.assertNotIn("MIGRATE_CUTOVER_NOT_YET_ENABLED", proc.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)
        drill = self._bundle("--non-interactive", "migrate", "export", "--intent=drill")
        self.assertEqual(drill.returncode, 2)
        self.assertIn("DRILL_CONSISTENT_SOURCE_REQUIRED", drill.stderr)
        self.assertNotIn("MIGRATE_EXPORT_NOT_YET_ENABLED", drill.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", drill.stderr)
        err = io.StringIO()
        self.assertEqual(mg.migrate_cli(["export", "--intent=drill"], err=err), 2)
        self.assertIn("DRILL_CONSISTENT_SOURCE_REQUIRED", err.getvalue())
        self.assertNotIn("MIGRATE_EXPORT_NOT_YET_ENABLED", err.getvalue())
        err = io.StringIO()
        self.assertEqual(mg.migrate_cli(["export", "--intent=cutover"], err=err), 2)
        self.assertIn("CUTOVER_BUNDLE_REQUIRED", err.getvalue())
        self.assertNotIn("MIGRATE_CUTOVER_NOT_YET_ENABLED", err.getvalue())
        # The closed-refusal mapping is still reachable by explicit gate injection.
        err = io.StringIO()
        with mock.patch.object(mg, "MIGRATE_CUTOVER_EXPORT_CLI_OPEN", False):
            self.assertEqual(mg.migrate_cli(["export", "--intent=cutover"], err=err), 2)
        self.assertIn("MIGRATE_CUTOVER_NOT_YET_ENABLED", err.getvalue())
        err = io.StringIO()
        with mock.patch.object(mg, "MIGRATE_DRILL_EXPORT_CLI_OPEN", False):
            self.assertEqual(mg.migrate_cli(["export", "--intent=drill"], err=err), 2)
        self.assertIn("MIGRATE_EXPORT_NOT_YET_ENABLED", err.getvalue())
        self.assertNotIn("DRILL_CONSISTENT_SOURCE_REQUIRED", err.getvalue())

    def _assert_open_unfreeze(self):
        proc = self._bundle("migrate", "unfreeze")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("MIGRATE_DRIVERS_REQUIRED", proc.stderr)
        self.assertNotIn("MIGRATE_UNFREEZE_NOT_YET_ENABLED", proc.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)
        err = io.StringIO()
        self.assertEqual(mg.migrate_cli(["unfreeze"], err=err), 2)
        self.assertIn("MIGRATE_DRIVERS_REQUIRED", err.getvalue())
        self.assertNotIn("MIGRATE_UNFREEZE_NOT_YET_ENABLED", err.getvalue())
        err = io.StringIO()
        with mock.patch.object(mg, "MIGRATE_UNFREEZE_CLI_OPEN", False):
            self.assertEqual(mg.migrate_cli(["unfreeze"], err=err), 2)
        self.assertIn("MIGRATE_UNFREEZE_NOT_YET_ENABLED", err.getvalue())
        self.assertNotIn("MIGRATE_DRIVERS_REQUIRED", err.getvalue())

    def test_dl92_deploy_local_migrate_export_is_wired(self):
        self._assert_open_export()

    def test_dl92_deploy_local_migrate_unfreeze_is_wired(self):
        self._assert_open_unfreeze()

    def test_dl145_deploy_local_migrate_export_is_wired(self):
        self._assert_open_export()

    def test_dl145_deploy_local_migrate_unfreeze_is_wired(self):
        self._assert_open_unfreeze()
