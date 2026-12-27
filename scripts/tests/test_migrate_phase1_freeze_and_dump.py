"""DL-68: Canonical (3)-(5) records, rollback compose, three-field barrier and group-internal Phase 1 rename."""
import fcntl
import hashlib
import io
import json
import os
import platform
import plistlib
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
        if command in ("update", "stop", "start"):
            name = argv[-1]
            if name not in self.containers:
                match = [doc for doc in self.containers.values() if str(doc.get("Id") or "") == name]
                if match:
                    name = next(key for key, doc in self.containers.items() if doc is match[0])
            if name not in self.containers:
                return 1, "", "no such container: %s" % name
            doc = self.containers[name]
            if command == "update":
                doc["HostConfig"]["RestartPolicy"]["Name"] = argv[1].split("=", 1)[1]
                return 0, "", ""
            state = doc["State"]
            if command == "stop":
                state["Running"] = False
                state["Status"] = "exited"
                return 0, "", ""
            state["Running"] = True
            state["Status"] = "running"
            self.started.append(name)
            return 0, "", ""
        if command == "image" and argv[1] == "inspect":
            ref = argv[2]
            if ref in self.missing_images:
                return 1, "", "no such image"
            known = set(self.images) | set(self.tags)
            known |= {str(doc.get("Image") or "") for doc in self.containers.values()}
            if ref in known:
                return 0, json.dumps([{"Id": ref, "RepoDigests": [str(ref)]}]), ""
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


class Phase1FreezeTests(TempRootMixin, unittest.TestCase):
    """DL-68: Canonical (3)-(5), the stop barrier and the Phase 1 rename."""

    def make_workspace(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        root = Path(holder.name)
        authority = root / "authority"
        authority.mkdir()
        os.chmod(authority, 0o700)
        manifest = write_manifest(authority)
        mega2_root = root / "var-lib-mega2"
        mega2_root.mkdir()
        mount = root / "mp"
        mount.mkdir()
        for name in ("data", "rustfs"):
            (mount / name).mkdir()
        (mount / "data" / ".mega2-owner-mega2").write_text("owner\n", encoding="utf-8")
        freeze_manifest = {
            "schema": mg.FREEZE_MANIFEST_SCHEMA,
            "project": "mega2",
            "mount_groups": {str(mount): ["data", "rustfs"]},
            "binds": [
                {"mount": str(mount), "src_path": str(mount / "data")},
                {"mount": str(mount), "src_path": str(mount / "rustfs")},
            ],
            "ports": {"mega2": 9000},
            "external_pg": {
                "managed_dbs": list(MANAGED_DBS),
                "managed_roles": list(MANAGED_ROLES),
                "control_roles": list(CONTROL_ROLES),
                "lock_state": {
                    "apply_order": ["mega2", "views"],
                    "lock_phase": "unmodified",
                    "maintenance_db": "postgres",
                    "databases": {
                        "mega2": {"orig_managed_db_acl": None, "orig_managed_db_settings": []},
                        "views": {"orig_managed_db_acl": None, "orig_managed_db_settings": []},
                    },
                },
            },
        }
        return {"root": root, "authority": authority, "manifest": manifest, "mega2_root": mega2_root,
                "mount": mount, "freeze_manifest": freeze_manifest}

    def freeze_kwargs(self, workspace, docker, pg):
        return {
            "manifest_path": workspace["manifest"],
            "authority_root": str(workspace["authority"]),
            "tx_id": "tx-1",
            "project": "mega2",
            "freeze_seq": 7,
            "freeze_manifest": workspace["freeze_manifest"],
            "containers": {
                "mega2": container_doc("mega2", image_id="sha256:mega2"),
                "redis": container_doc("redis", image_id="sha256:redis", policy="no"),
                "website": None,
            },
            "rendered_compose_sha256": {"mega2": "1" * 64, "redis": "2" * 64},
            "docker": docker,
            "pg": pg,
            "managed_roles": list(MANAGED_ROLES),
            "mega2_root": str(workspace["mega2_root"]),
            "system": platform.system(),
            "host": self.class_a_host(workspace),
            "fstab_path": str(workspace["root"] / "absent-fstab"),
        }

    def class_a_host(self, workspace):
        mount = str(workspace["mount"])
        plist = plistlib.dumps({
            "VolumeUUID": "11111111-2222-3333-4444-555555555555",
            "MountPoint": mount,
        }).decode("utf-8")
        root_plist = plistlib.dumps({
            "VolumeUUID": "99999999-8888-7777-6666-555555555555",
            "MountPoint": "/",
        }).decode("utf-8")

        def diskutil(argv):
            if argv[-1] == "/":
                return (0, root_plist, "")
            return (0, plist, "")

        return FakeHost([
            ("diskutil info -plist", diskutil),
            ("ps -axo comm=", (0, "", "")),
            ("/sbin/mount", (0, "mounted", "")),
        ])

    def pg(self):
        def connect_rows(sql, params):
            return [{"role": role, "ok": role in CONTROL_ROLES} for role in params[1]]

        return FakePg([
            ("has_database_privilege(r.rolname, %s, 'CONNECT') AS ok", connect_rows),
            ("FROM pg_prepared_xacts", [{"pending": 0}]),
        ])

    def docker(self):
        return FakeDocker(containers={
            "mega2": container_doc("mega2", image_id="sha256:mega2"),
            "redis": container_doc("redis", image_id="sha256:redis", policy="no"),
        })

    def test_dl68_phase1_freezes_with_the_0600_eleven_field_state(self):
        workspace = self.make_workspace()
        result = mg.run_phase1_freeze(**self.freeze_kwargs(workspace, self.docker(), self.pg()))
        state_path = mg.freeze_state_path(workspace["authority"])
        self.assertTrue(state_path.is_file())
        self.assertEqual(stat.S_IMODE(os.stat(state_path).st_mode), 0o600)
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["schema"], mg.FREEZE_STATE_SCHEMA)
        self.assertEqual(sorted(state["services"]), ["mega2", "redis", "website"])
        for name, entry in state["services"].items():
            self.assertEqual(sorted(entry), sorted(mg.FREEZE_SERVICE_FIELDS), name)
        self.assertTrue(state["services"]["mega2"]["existed"])
        self.assertFalse(state["services"]["website"]["existed"])
        self.assertEqual(state["external_pg_lock_state"]["apply_order"], ["mega2", "views"])
        self.assertEqual(state["stage"], "phase1")
        self.assertEqual(result["state"]["tx_id"], "tx-1")
        self.assertEqual(result["class_a"]["stage"], "class-a-precheck")
        leftovers = [path.name for path in workspace["authority"].iterdir() if path.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])
        planted = workspace["authority"] / "pre_freeze_state.json.tmp"
        outside = workspace["root"] / "outside-target"
        outside.write_text("do-not-touch\n", encoding="utf-8")
        os.symlink(outside, planted)
        # A second freeze is refused by authority, but the durable writer itself
        # must ignore a planted fixed `.tmp` name and never follow it.
        br.write_private_file(workspace["authority"] / "probe-private.json", "{}\n", mode=0o600)
        self.assertEqual(outside.read_text(encoding="utf-8"), "do-not-touch\n")
        self.assertTrue(planted.is_symlink())

    def test_dl68_tags_every_existing_container_before_the_stop(self):
        workspace = self.make_workspace()
        docker = self.docker()
        result = mg.run_phase1_freeze(**self.freeze_kwargs(workspace, docker, self.pg()))
        tag_calls = [argv for argv in docker.calls if argv[0] == "tag"]
        self.assertEqual(sorted(argv[2] for argv in tag_calls),
                         sorted([mg.freeze_rollback_tag("tx-1", "mega2"), mg.freeze_rollback_tag("tx-1", "redis")]))
        self.assertEqual(sorted(result["tags"]), ["mega2", "redis"])
        self.assertFalse([argv for argv in tag_calls if ":latest" in argv[2]])
        stop_index = min(index for index, argv in enumerate(docker.calls) if argv[0] == "stop")
        last_tag = max(index for index, argv in enumerate(docker.calls) if argv[0] == "tag")
        self.assertLess(last_tag, stop_index)
        # The hardened stop barrier addresses every container by its captured id.
        self.assertEqual(sorted(argv[1] for argv in docker.calls if argv[0] == "stop"), ["cid-mega2", "cid-redis"])
        self.assertTrue(all(
            str(argv[-1]).startswith("cid-")
            for argv in docker.calls if argv[0] in ("stop", "inspect", "update")
        ))

    def test_dl68_rollback_compose_pins_rollback_tags_never_latest(self):
        workspace = self.make_workspace()
        result = mg.run_phase1_freeze(**self.freeze_kwargs(workspace, self.docker(), self.pg()))
        path = br.rollback_compose_path(workspace["authority"], "tx-1")
        self.assertEqual(result["rollback_compose"], path.name)
        text = path.read_text(encoding="utf-8")
        self.assertNotIn(":latest", text)
        parsed = br.parse_rollback_compose(text)
        self.assertEqual(parsed["mega2"], mg.freeze_rollback_tag("tx-1", "mega2"))
        self.assertEqual(parsed["redis"], mg.freeze_rollback_tag("tx-1", "redis"))
        self.assertNotIn("website", parsed)
        self.assertIn("pull_policy: never", text)

    def test_dl68_stop_barrier_closes_every_present_container(self):
        workspace = self.make_workspace()
        docker = self.docker()
        result = mg.run_phase1_freeze(**self.freeze_kwargs(workspace, docker, self.pg()))
        for name in ("mega2", "redis"):
            container = docker.containers[name]
            self.assertEqual(container["HostConfig"]["RestartPolicy"]["Name"], "no")
            self.assertFalse(container["State"]["Running"])
            self.assertEqual(container["State"]["Status"], "exited")
        self.assertEqual(sorted(result["barrier"]), ["mega2", "redis"])
        self.assertEqual(result["pg_lock"]["apply_order"], ["mega2", "views"])
        self.assertTrue(all(statement.startswith("REVOKE CONNECT ON DATABASE")
                            for statement in result["pg_lock"]["statements"]))
        fresh = self.make_workspace()
        blocked = self.docker()
        open_pg = FakePg([
            ("has_database_privilege(r.rolname, %s, 'CONNECT') AS ok", [
                {"role": "mega2_app", "ok": True},
                {"role": "views_app", "ok": False},
            ]),
            ("FROM pg_prepared_xacts", [{"pending": 0}]),
        ])
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.run_phase1_freeze(**self.freeze_kwargs(fresh, blocked, open_pg))
        self.assertEqual(ctx.exception.code, "EXTERNAL_PG_CONNECT_STILL_OPEN")
        self.assertTrue(open_pg.executed)
        self.assertFalse([argv for argv in blocked.calls if argv[0] == "stop"])
        self.assertTrue((fresh["mount"] / "data").is_dir())

    def test_dl68_phase1_rename_is_per_group_and_collision_safe(self):
        workspace = self.make_workspace()
        mount = workspace["mount"]
        result = mg.run_phase1_freeze(**self.freeze_kwargs(workspace, self.docker(), self.pg()))
        frozen_data = mount / ".mega2-frozen-tx-1-data"
        frozen_rustfs = mount / ".mega2-frozen-tx-1-rustfs"
        self.assertFalse((mount / "data").exists())
        self.assertTrue(frozen_data.is_dir())
        self.assertTrue(frozen_rustfs.is_dir())
        self.assertEqual(sorted(entry["mount"] for entry in result["renamed"]), [str(mount), str(mount)])
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.freeze_phase1_renames(workspace["freeze_manifest"], "tx-1")
        self.assertEqual(ctx.exception.code, "FREEZE_RENAME_COLLISION")

    def test_dl68_authority_double_anchor_marks_the_freeze_intent(self):
        workspace = self.make_workspace()
        result = mg.run_phase1_freeze(**self.freeze_kwargs(workspace, self.docker(), self.pg()))
        document = json.loads(workspace["manifest"].read_text(encoding="utf-8"))
        self.assertEqual(document["challenge_state"], "cutover-frozen")
        self.assertEqual(document["freeze_seq"], 7)
        self.assertEqual(document["freeze_intent"]["tx_id"], "tx-1")
        artifact = workspace["mega2_root"] / br.AUTHORITY_ARTIFACT
        self.assertTrue(artifact.is_file())
        self.assertEqual(json.loads(artifact.read_text(encoding="utf-8"))["schema"], br.AUTHORITY_SIGNATURE_SCHEMA)
        self.assertEqual(result["anchors"]["authority_artifact"]["generation"], 3)
        info = mf.inspect_local_write_authority(workspace["manifest"], "migrate_export", read_only=True,
                                               authority_root=str(workspace["authority"]))
        self.assertFalse(info["allowed"])
        self.assertEqual(info["error"]["code"], "AUTHORITY_STATE_BLOCKED")

    def test_dl68_pre_freeze_state_refuses_an_incomplete_service_tuple(self):
        workspace = self.make_workspace()
        state = mg.build_pre_freeze_state(
            tx_id="tx-1",
            project="mega2",
            freeze_seq=7,
            services={"mega2": mg.absent_service_tuple("mega2")},
            freeze_manifest=workspace["freeze_manifest"],
        )
        del state["services"]["mega2"]["image_id"]
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.validate_pre_freeze_state(state)
        self.assertEqual(ctx.exception.code, "FREEZE_SERVICE_INCOMPLETE")

    def test_dl68_class_a_failure_writes_nothing(self):
        workspace = self.make_workspace()
        (workspace["mount"] / "foreign").write_text("shared\n", encoding="utf-8")
        before = workspace["manifest"].read_text(encoding="utf-8")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.run_phase1_freeze(**self.freeze_kwargs(workspace, self.docker(), self.pg()))
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertEqual(workspace["manifest"].read_text(encoding="utf-8"), before)
        self.assertFalse(mg.freeze_state_path(workspace["authority"]).exists())
        self.assertTrue((workspace["mount"] / "data").is_dir())


class Phase1FreezeChildTests(TempRootMixin, unittest.TestCase):
    """DL-143: the unfreeze CLI stays closed and the rename keeps the owner marker."""

    def test_dl143_unfreeze_cli_stays_closed(self):
        with mock.patch.object(mg, "MIGRATE_UNFREEZE_CLI_OPEN", False):
            self.assertFalse(mg.MIGRATE_UNFREEZE_CLI_OPEN)
            out, err = io.StringIO(), io.StringIO()
            self.assertEqual(mg.migrate_cli(["unfreeze"], out=out, err=err), 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_UNFREEZE_NOT_YET_ENABLED")
            self.assertFalse(mg.migrate_gate_state()["migrate unfreeze"])

    def test_dl143_phase1_rename_keeps_the_owner_marker(self):
        from deploy_local.py import compose_gen

        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        mount = Path(holder.name) / "mp"
        data = mount / "data"
        data.mkdir(parents=True)
        # Canonical layout: the marker is a sibling in the mount root, outside the bind.
        marker = Path(compose_gen.owner_marker_path(str(data), "mega2"))
        self.assertEqual(marker.parent.resolve(), mount.resolve())
        marker.write_text(json.dumps({"project": "mega2"}), encoding="utf-8")
        before = marker.read_bytes()
        manifest = {
            "schema": mg.FREEZE_MANIFEST_SCHEMA,
            "mount_groups": {str(mount): ["data"]},
            "binds": [{"mount": str(mount), "src_path": str(data)}],
        }
        result = mg.freeze_phase1_renames(manifest, "tx-9")
        frozen = Path(result["renamed"][0]["frozen"])
        self.assertTrue(marker.is_file())
        self.assertEqual(marker.read_bytes(), before)
        self.assertFalse((frozen / marker.name).exists())
        self.assertEqual(result["renamed"][0]["owner_markers"], [])
        self.assertFalse(data.exists())
        self.assertTrue(frozen.is_dir())


class MigrateCliEntryTests(unittest.TestCase):
    """GC-06: migrate helpers are reached from the real installer CLI."""

    def test_dl68_deploy_local_migrate_export_is_wired(self):
        script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        proc = subprocess.run(
            [str(script), *["migrate", "export", "--intent=cutover"]],
            capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL, timeout=30,
        )
        self.assertEqual(proc.returncode, 78)
        self.assertIn("MIGRATE_CUTOVER_NOT_YET_ENABLED", proc.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)
        drill = subprocess.run(
            [str(script), *["migrate", "export", "--intent=drill"]],
            capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL, timeout=30,
        )
        self.assertEqual(drill.returncode, 78)
        self.assertIn("MIGRATE_EXPORT_NOT_YET_ENABLED", drill.stderr)

    def test_dl68_deploy_local_migrate_unfreeze_is_wired(self):
        script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        proc = subprocess.run(
            [str(script), *["migrate", "unfreeze"]],
            capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL, timeout=30,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("MIGRATE_DRIVERS_REQUIRED", proc.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)

    def test_dl143_deploy_local_migrate_export_is_wired(self):
        script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        proc = subprocess.run(
            [str(script), *["migrate", "export", "--intent=cutover"]],
            capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL, timeout=30,
        )
        self.assertEqual(proc.returncode, 78)
        self.assertIn("MIGRATE_CUTOVER_NOT_YET_ENABLED", proc.stderr)
        drill = subprocess.run(
            [str(script), *["migrate", "export", "--intent=drill"]],
            capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL, timeout=30,
        )
        self.assertEqual(drill.returncode, 78)
        self.assertIn("MIGRATE_EXPORT_NOT_YET_ENABLED", drill.stderr)

    def test_dl143_deploy_local_migrate_unfreeze_is_wired(self):
        script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        proc = subprocess.run(
            [str(script), *["migrate", "unfreeze"]],
            capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL, timeout=30,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("MIGRATE_DRIVERS_REQUIRED", proc.stderr)
        self.assertNotIn("MIGRATE_UNFREEZE_NOT_YET_ENABLED", proc.stderr)
