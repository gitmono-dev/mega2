"""DL-68: Phase 1 freeze records, rollback pins, CID barrier and renames."""
import hashlib
import io
import json
import os
import platform
import plistlib
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import backup_restore as br
from deploy_local.py import manifest as mf
from deploy_local.py import migrator as mg

CONTROL_ROLES = ("mega2_admin", "mega2_export")
MANAGED_ROLES = ("mega2_app", "views_app")
MANAGED_DBS = ("mega2", "views")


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
        "HostConfig": {"RestartPolicy": {"Name": policy, "MaximumRetryCount": 0}},
        "RestartCount": 0,
    }


class FakePg:
    def __init__(self, answers=None):
        self.answers = list(answers or [])
        self.queries = []
        self.executed = []

    def query(self, sql, params=()):
        self.queries.append((sql, tuple(params)))
        for needle, rows in self.answers:
            if needle in sql:
                return list(rows(sql, params) if callable(rows) else rows)
        return []

    def execute(self, sql, params=()):
        self.executed.append((sql, tuple(params)))
        return 1


class FakeDocker:
    def __init__(self, containers=None):
        self.containers = {name: json.loads(json.dumps(doc)) for name, doc in (containers or {}).items()}
        self.volumes = {}
        self.calls = []
        self.tags = {}

    def _key(self, target):
        if target in self.containers:
            return target
        for name, doc in self.containers.items():
            if str(doc.get("Id") or "") == target:
                return name
        return None

    def orphan_freeze_tags(self):
        return []

    def run(self, argv, *rest):
        if rest:
            argv = [str(argv)] + [str(part) for part in rest]
        else:
            argv = [str(part) for part in argv]
        self.calls.append(list(argv))
        command = argv[0]
        if command == "inspect" and len(argv) == 2:
            key = self._key(argv[1])
            if key is None:
                return 1, "", "no such container: %s" % argv[1]
            return 0, json.dumps([self.containers[key]]), ""
        if command == "volume" and len(argv) >= 2 and argv[1] == "inspect":
            name = argv[-1]
            if name not in self.volumes:
                return 1, "", "no such volume: %s" % name
            return 0, json.dumps([self.volumes[name]]), ""
        if command == "volume" and len(argv) >= 2 and argv[1] == "create":
            name = argv[argv.index("--name") + 1] if "--name" in argv else argv[-1]
            labels = {}
            for index, item in enumerate(argv):
                if item == "--label":
                    key, _, value = argv[index + 1].partition("=")
                    labels[key] = value
            self.volumes[name] = {"Name": name, "Labels": labels}
            return 0, name + "\n", ""
        if command == "run" and "--name" in argv:
            name = argv[argv.index("--name") + 1]
            cid = ("f" * 62) + str(len(self.containers)).zfill(2)
            labels = {}
            for index, item in enumerate(argv):
                if item == "--label":
                    key, _, value = argv[index + 1].partition("=")
                    labels[key] = value
            mounts = []
            if name.startswith("mega2-auth-"):
                volume_name = name
                self.volumes.setdefault(volume_name, {"Name": volume_name, "Labels": labels})
                mounts.append({"Type": "volume", "Name": volume_name, "Destination": "/var/run/mega2-authority-pin", "RW": False})
            self.containers[name] = {
                "Name": "/" + name,
                "Id": cid,
                "Image": "mega2:freeze-lock",
                "Config": {"Image": "mega2:freeze-lock", "Labels": labels},
                "State": {"Status": "running", "Running": True, "ExitCode": 0},
                "HostConfig": {"RestartPolicy": {"Name": "always", "MaximumRetryCount": 0}},
                "RestartCount": 0,
                "Mounts": mounts,
            }
            return 0, cid + "\n", ""
        if command == "rm":
            target = argv[-1]
            key = self._key(target)
            if key is not None:
                self.containers.pop(key, None)
            return 0, target + "\n", ""
        if command == "tag":
            self.tags[argv[2]] = argv[1]
            return 0, "", ""
        if command == "update":
            key = self._key(argv[-1])
            if key is None:
                return 1, "", "no such container: %s" % argv[-1]
            self.containers[key]["HostConfig"]["RestartPolicy"]["Name"] = argv[1].split("=", 1)[1]
            return 0, "", ""
        if command == "stop":
            key = self._key(argv[-1])
            if key is None:
                return 1, "", "no such container: %s" % argv[-1]
            state = self.containers[key]["State"]
            state["Running"] = False
            state["Status"] = "exited"
            return 0, "", ""
        if command == "image" and argv[1] == "inspect":
            image_id = argv[2]
            return 0, json.dumps([{"Id": image_id, "RepoDigests": ["mega2@%s" % image_id]}]), ""
        return 1, "", "unsupported command: %s" % command


class FakeHost:
    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def run(self, argv):
        argv = [str(part) for part in argv]
        self.calls.append(argv)
        return self.answers(argv)


def connect_rows(sql, params):
    _db, roles = params
    return [{"role": role, "ok": role in CONTROL_ROLES} for role in roles]


class Phase1FreezeTests(unittest.TestCase):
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
        layers = root / "layers"
        runs = root / "runs"
        layers.mkdir()
        runs.mkdir()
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
        return {
            "root": root, "authority": authority, "manifest": manifest, "mega2_root": mega2_root,
            "mount": mount, "freeze_manifest": freeze_manifest, "layers": layers, "runs": runs,
        }

    def class_a_host(self, workspace):
        mount_plist = plistlib.dumps({
            "VolumeUUID": "11111111-2222-3333-4444-555555555555",
            "MountPoint": "/Volumes/Data",
        }).decode("utf-8")
        root_plist = plistlib.dumps({
            "VolumeUUID": "99999999-8888-7777-6666-555555555555",
            "MountPoint": "/",
        }).decode("utf-8")

        def answer(argv):
            text = " ".join(argv)
            if "diskutil" in text and "-plist" in text:
                return (0, root_plist if argv[-1] == "/" else mount_plist, "")
            if text == "/sbin/mount":
                return (0, "mounted", "")
            if text == "ps -axo comm=":
                return (0, "/sbin/launchd\n", "")
            if text == "pgrep -x vifs":
                return (1, "", "")
            return (1, "", "unsupported")

        return FakeHost(answer)

    def pg(self):
        return FakePg([
            ("FROM pg_prepared_xacts", [{"pending": 0}]),
            ("has_database_privilege(r.rolname, %s, 'CONNECT') AS ok", connect_rows),
        ])

    def docker(self):
        return FakeDocker(containers={
            "mega2": container_doc("mega2", image_id="sha256:mega2"),
            "redis": container_doc("redis", image_id="sha256:redis", policy="no"),
        })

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
            "system": "Darwin",
            "host": self.class_a_host(workspace),
            "fstab_path": str(workspace["root"] / "absent-fstab"),
            "layers": [str(workspace["layers"])],
            "extra_roots": [str(workspace["runs"])],
        }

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
        self.assertTrue(state["services"]["mega2"]["was_running"])
        self.assertEqual(state["services"]["mega2"]["repo_digests"], ["mega2@sha256:mega2"])
        self.assertFalse(state["services"]["website"]["existed"])
        self.assertEqual(state["external_pg_lock_state"]["apply_order"], ["mega2", "views"])
        self.assertEqual(state["external_pg_lock_state"]["lock_phase"], "revoked")
        self.assertEqual(state["stage"], "phase1")
        self.assertIn("data", json.dumps(state["tree_modes"]))
        self.assertEqual(len(state["planned_renames"]), 2)
        self.assertEqual(result["state"]["tx_id"], "tx-1")
        self.assertEqual(result["class_a"]["stage"], "class-a-precheck")
        outside = workspace["root"] / "outside-target"
        outside.write_text("do-not-touch\n", encoding="utf-8")
        planted = workspace["authority"] / "probe-private.json.tmp"
        os.symlink(outside, planted)
        published = br.write_private_file(workspace["authority"] / "probe-private.json", "{}\n", mode=0o600)
        self.assertEqual(outside.read_text(encoding="utf-8"), "do-not-touch\n")
        self.assertTrue(planted.is_symlink())
        self.assertEqual(published.read_text(encoding="utf-8"), "{}\n")
        self.assertEqual(stat.S_IMODE(os.stat(published).st_mode), 0o600)
        before = state_path.read_text(encoding="utf-8")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.run_phase1_freeze(**self.freeze_kwargs(workspace, self.docker(), self.pg()))
        self.assertEqual(ctx.exception.code, "AUTHORITY_STATE_BLOCKED")
        self.assertEqual(state_path.read_text(encoding="utf-8"), before)

    def test_dl68_tags_every_existing_container_before_the_stop(self):
        workspace = self.make_workspace()
        docker = self.docker()
        result = mg.run_phase1_freeze(**self.freeze_kwargs(workspace, docker, self.pg()))
        tag_calls = [argv for argv in docker.calls if argv[0] == "tag"]
        self.assertEqual(
            sorted(argv[2] for argv in tag_calls),
            sorted([mg.freeze_rollback_tag("tx-1", "mega2"), mg.freeze_rollback_tag("tx-1", "redis")]),
        )
        self.assertTrue(all(argv[1].startswith("sha256:") for argv in tag_calls))
        self.assertTrue(all(argv[2].startswith("mega2-rollback/mega2/") for argv in tag_calls))
        self.assertEqual(sorted(result["tags"]), ["mega2", "redis"])
        self.assertFalse([argv for argv in tag_calls if ":latest" in argv[2]])
        stop_index = min(index for index, argv in enumerate(docker.calls) if argv[0] == "stop")
        last_tag = max(index for index, argv in enumerate(docker.calls) if argv[0] == "tag")
        self.assertLess(last_tag, stop_index)
        self.assertEqual(sorted(argv[-1] for argv in docker.calls if argv[0] == "stop"), ["cid-mega2", "cid-redis"])
        self.assertTrue(all(
            argv[-1] in ("cid-mega2", "cid-redis")
            or argv[-1].startswith("mega2-lock-")
            or (len(argv[-1]) == 64 and all(c in "0123456789abcdef" for c in argv[-1]))
            for argv in docker.calls if argv[0] in ("stop", "update", "inspect")
        ))

    def test_dl68_rollback_compose_pins_rollback_tags_never_latest(self):
        workspace = self.make_workspace()
        result = mg.run_phase1_freeze(**self.freeze_kwargs(workspace, self.docker(), self.pg()))
        path = br.rollback_compose_path(workspace["authority"], "tx-1")
        self.assertEqual(result["rollback_compose"], path.name)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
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
        self.assertEqual(len(result["pg_lock"]["statements"]), 2)
        self.assertTrue(all(statement.startswith("REVOKE CONNECT ON DATABASE") for statement in result["pg_lock"]["statements"]))
        fresh = self.make_workspace()
        blocked = self.docker()
        open_pg = FakePg([
            ("FROM pg_prepared_xacts", [{"pending": 0}]),
            ("has_database_privilege(r.rolname, %s, 'CONNECT') AS ok", [{"role": "mega2_app", "ok": True}]),
        ])
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.run_phase1_freeze(**self.freeze_kwargs(fresh, blocked, open_pg))
        self.assertEqual(ctx.exception.code, "EXTERNAL_PG_CONNECT_STILL_OPEN")
        self.assertTrue(open_pg.executed)
        self.assertFalse([argv for argv in blocked.calls if argv[0] == "stop"])
        self.assertTrue((fresh["mount"] / "data").is_dir())
        partial = self.make_workspace()
        partial_docker = self.docker()
        partial_pg = FakePg([
            ("FROM pg_prepared_xacts", [{"pending": 0}]),
            ("has_database_privilege(r.rolname, %s, 'CONNECT') AS ok", [{"role": "mega2_app", "ok": False}]),
        ])
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.run_phase1_freeze(**self.freeze_kwargs(partial, partial_docker, partial_pg))
        self.assertEqual(ctx.exception.code, "BACKUP_CONSISTENCY_UNPROVABLE")
        self.assertFalse([argv for argv in partial_docker.calls if argv[0] == "stop"])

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
        blocked = self.make_workspace()
        (blocked["mount"] / ".mega2-frozen-tx-1-rustfs").mkdir()
        before = blocked["manifest"].read_text(encoding="utf-8")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.run_phase1_freeze(**self.freeze_kwargs(blocked, self.docker(), self.pg()))
        self.assertEqual(ctx.exception.code, "FREEZE_RENAME_COLLISION")
        self.assertEqual(blocked["manifest"].read_text(encoding="utf-8"), before)
        self.assertTrue((blocked["mount"] / "data").is_dir())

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
        info = mf.inspect_local_write_authority(
            workspace["manifest"], "migrate_export", read_only=True, authority_root=str(workspace["authority"]),
        )
        self.assertFalse(info["allowed"])
        self.assertEqual(info["error"]["code"], "AUTHORITY_STATE_BLOCKED")

    def test_dl68_pre_freeze_state_refuses_an_incomplete_service_tuple(self):
        workspace = self.make_workspace()
        state = mg.build_pre_freeze_state(
            tx_id="tx-1", project="mega2", freeze_seq=7,
            services={"mega2": mg.absent_service_tuple("mega2")},
            freeze_manifest=workspace["freeze_manifest"],
        )
        del state["services"]["mega2"]["image_id"]
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.validate_pre_freeze_state(state)
        self.assertEqual(ctx.exception.code, "FREEZE_SERVICE_INCOMPLETE")
        empty = json.loads(json.dumps(workspace["freeze_manifest"]))
        empty["external_pg"]["lock_state"] = {"no_external_pg": True, "apply_order": [], "databases": {}}
        bundled = mg.build_pre_freeze_state(
            tx_id="tx-1", project="mega2", freeze_seq=7,
            services={"mega2": mg.absent_service_tuple("mega2")},
            freeze_manifest=empty,
        )
        self.assertEqual(bundled["external_pg_lock_state"]["no_external_pg"], True)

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

    def test_dl68_prepared_transactions_and_vifs_block_before_anchors(self):
        workspace = self.make_workspace()
        before = workspace["manifest"].read_text(encoding="utf-8")
        pending = FakePg([
            ("FROM pg_prepared_xacts", [{"pending": 3}]),
            ("has_database_privilege(r.rolname, %s, 'CONNECT') AS ok", connect_rows),
        ])
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.run_phase1_freeze(**self.freeze_kwargs(workspace, self.docker(), pending))
        self.assertEqual(ctx.exception.code, "EXTERNAL_PG_PREPARED_XACTS_PRESENT")
        self.assertEqual(workspace["manifest"].read_text(encoding="utf-8"), before)
        self.assertFalse(mg.freeze_state_path(workspace["authority"]).exists())


    def test_dl68_prepared_and_compose_precede_stop(self):
        workspace = self.make_workspace()
        docker = self.docker()
        original = docker.run

        def checked(argv, *rest):
            command = argv[0]
            if command == "stop":
                path = mg.freeze_state_path(workspace["authority"])
                self.assertTrue(path.is_file())
                self.assertIn(json.loads(path.read_text(encoding="utf-8"))["stage"], ("compose", "revoking", "revoked"))
                self.assertTrue(br.rollback_compose_path(workspace["authority"], "tx-1").is_file())
            return original(argv, *rest)

        docker.run = checked
        result = mg.run_phase1_freeze(**self.freeze_kwargs(workspace, docker, self.pg()))
        self.assertEqual(result["state"]["stage"], "phase1")

    def test_dl68_adoption_and_utf8_manifest_hash(self):
        workspace = self.make_workspace()
        workspace["manifest"].unlink()
        result = mg.run_phase1_freeze(**self.freeze_kwargs(workspace, self.docker(), self.pg()))
        document = json.loads(workspace["manifest"].read_text(encoding="utf-8"))
        self.assertTrue(document["deployment_id"])
        self.assertEqual(document["challenge_state"], "cutover-frozen")
        artifact = workspace["mega2_root"] / br.AUTHORITY_ARTIFACT
        self.assertTrue(artifact.is_file())
        signature = json.loads(artifact.read_text(encoding="utf-8"))
        committed = workspace["manifest"].read_bytes()
        self.assertEqual(signature["manifest_sha256"], hashlib.sha256(committed).hexdigest())
        self.assertEqual(result["state"]["stage"], "phase1")

    def test_dl68_scope_and_atomic_rename(self):
        workspace = self.make_workspace()
        workspace["freeze_manifest"]["external_pg"]["lock_state"]["apply_order"] = ["mega2"]
        with self.assertRaises(mg.MigrateError) as caught:
            mg.run_phase1_freeze(**self.freeze_kwargs(workspace, self.docker(), self.pg()))
        self.assertEqual(caught.exception.code, "FREEZE_STATE_PG_LOCK")
        self.assertFalse(mg.freeze_state_path(workspace["authority"]).exists())
        other = self.make_workspace()
        source = other["root"] / "source"
        source.mkdir()
        target = other["root"] / "target"
        mg._rename_noreplace(str(source), str(target))
        self.assertTrue(target.is_dir())
        target.mkdir(exist_ok=True)
        with self.assertRaises(mg.MigrateError):
            mg._rename_noreplace(str(other["root"] / "source"), str(target))


class MigrateCliEntryTests(unittest.TestCase):
    def test_dl68_deploy_local_migrate_export_is_wired(self):
        script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        proc = subprocess.run(
            [str(script), "--non-interactive", "migrate", "export", "--intent=cutover"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 78)
        self.assertIn("MIGRATE_CUTOVER_NOT_YET_ENABLED", proc.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)
        drill = subprocess.run(
            [str(script), "--non-interactive", "migrate", "export", "--intent=drill"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(drill.returncode, 78)
        self.assertIn("MIGRATE_EXPORT_NOT_YET_ENABLED", drill.stderr)

    def test_dl68_deploy_local_migrate_unfreeze_is_wired(self):
        script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        proc = subprocess.run(
            [str(script), "--non-interactive", "migrate", "unfreeze"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 78)
        self.assertIn("MIGRATE_UNFREEZE_NOT_YET_ENABLED", proc.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)


from deploy_local.py import compose_gen as cg


class Phase1FreezeChildTests(unittest.TestCase):
    """DL-143: the unfreeze CLI stays closed and the rename keeps the owner marker."""

    def _helper(self):
        helper = Phase1FreezeTests()
        helper.addCleanup = self.addCleanup
        return helper

    def _canonical_marker(self, bind, role, *, project="mega2", overrides=None):
        """Write the marker exactly the way compose_gen produces it."""
        path = Path(cg.owner_marker_path(str(bind), role))
        info = os.stat(str(bind))
        payload = {
            "authority_schema": 1,
            "authority_root": "",
            "dev": int(info.st_dev),
            "ino": int(info.st_ino),
            "project": project,
            "realpath": cg._canonical_physical_path(str(bind)),
            "role": role,
        }
        if overrides:
            payload.update(overrides)
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_dl143_unfreeze_cli_stays_closed(self):
        self.assertFalse(mg.MIGRATE_UNFREEZE_CLI_OPEN)
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(mg.migrate_cli(["unfreeze"], out=out, err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_UNFREEZE_NOT_YET_ENABLED")
        self.assertFalse(mg.migrate_gate_state()["migrate unfreeze"])
        script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        proc = subprocess.run(
            [str(script), "--non-interactive", "migrate", "unfreeze"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 78)
        self.assertIn("MIGRATE_UNFREEZE_NOT_YET_ENABLED", proc.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)

    def test_dl143_phase1_freeze_keeps_canonical_owner_marker(self):
        helper = self._helper()
        workspace = helper.make_workspace()
        data_marker = self._canonical_marker(workspace["mount"] / "data", "mega2")
        rustfs_marker = self._canonical_marker(workspace["mount"] / "rustfs", "rustfs")
        before = {data_marker: data_marker.read_bytes(), rustfs_marker: rustfs_marker.read_bytes()}
        proof = mg.check_mount_groups_exclusive(workspace["freeze_manifest"])
        self.assertEqual(proof["foreign"], [])
        self.assertIn(data_marker.name, proof["entries"][str(workspace["mount"])])
        result = mg.run_phase1_freeze(**helper.freeze_kwargs(workspace, helper.docker(), helper.pg()))
        self.assertEqual(result["state"]["stage"], "phase1")
        for marker, payload in before.items():
            self.assertTrue(marker.is_file())
            self.assertEqual(marker.read_bytes(), payload)
        self.assertFalse((workspace["mount"] / "data").exists())
        self.assertFalse((workspace["mount"] / "rustfs").exists())
        self.assertTrue((workspace["mount"] / ".mega2-frozen-tx-1-data").is_dir())
        self.assertTrue((workspace["mount"] / ".mega2-frozen-tx-1-rustfs").is_dir())
        self.assertFalse((workspace["mount"] / ".mega2-frozen-tx-1-data" / data_marker.name).exists())

    def test_dl143_phase1_freeze_refuses_foreign_owner_marker(self):
        helper = self._helper()
        workspace = helper.make_workspace()
        foreign = workspace["mount"] / ".mega2-owner-postgres-deadbeefdead.json"
        foreign.write_text("foreign\n", encoding="utf-8")
        before = workspace["manifest"].read_text(encoding="utf-8")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.run_phase1_freeze(**helper.freeze_kwargs(workspace, helper.docker(), helper.pg()))
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertIn(foreign.name, ctx.exception.message)
        self.assertEqual(workspace["manifest"].read_text(encoding="utf-8"), before)
        self.assertFalse(mg.freeze_state_path(workspace["authority"]).exists())
        self.assertTrue((workspace["mount"] / "data").is_dir())
        self.assertTrue(foreign.is_file())
        expected_tag = mg.freeze_rollback_tag("tx-1", "mega2", "mega2")
        self.assertEqual(expected_tag, "mega2-rollback/mega2/tx-1:mega2")
        self.assertTrue(expected_tag.split("/")[-1].count(":") == 1)
        docs = (Path(__file__).resolve().parents[2] / "docs" / "deployment.md").read_text(encoding="utf-8")
        zh = (Path(__file__).resolve().parents[2] / "docs" / "deployment.zh.md").read_text(encoding="utf-8")
        for blob in (docs, zh):
            self.assertIn("mega2-rollback/<project>/<tx>:<service>", blob)
            self.assertIn("planned_renames", blob)
            self.assertIn(".mega2-owner-<role>-<digest>.json", blob)
            self.assertIn("FREEZE_RENAME_ATOMIC_UNSUPPORTED", blob)
            self.assertNotIn("mega2-rollback/<project>/<tx>-<service>", blob)
            self.assertNotIn("mega2-rollback-migrate:", blob)
            self.assertNotIn("unfreeze_lvm_group_rw", blob)

    def test_dl143_phase1_freeze_refuses_another_projects_marker(self):
        helper = self._helper()
        workspace = helper.make_workspace()
        marker = self._canonical_marker(workspace["mount"] / "data", "mega2", project="other")
        before = workspace["manifest"].read_text(encoding="utf-8")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.run_phase1_freeze(**helper.freeze_kwargs(workspace, helper.docker(), helper.pg()))
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertIn(marker.name, ctx.exception.message)
        self.assertEqual(workspace["manifest"].read_text(encoding="utf-8"), before)
        self.assertFalse(mg.freeze_state_path(workspace["authority"]).exists())
        self.assertTrue(marker.is_file())

    def test_dl143_phase1_freeze_refuses_a_marker_copied_from_another_mount(self):
        helper = self._helper()
        workspace = helper.make_workspace()
        other = workspace["root"] / "mp2"
        other.mkdir()
        (other / "views").mkdir()
        manifest = workspace["freeze_manifest"]
        manifest["mount_groups"][str(other)] = ["views"]
        manifest["binds"].append({"mount": str(other), "src_path": str(other / "views")})
        source = self._canonical_marker(workspace["mount"] / "data", "mega2")
        stolen = other / source.name
        stolen.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.check_mount_groups_exclusive(manifest)
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertIn(stolen.name, ctx.exception.message)
        self.assertTrue(stolen.is_file())
        self.assertTrue(source.is_file())

    def test_dl143_phase1_freeze_refuses_a_marker_that_is_not_a_regular_file(self):
        helper = self._helper()
        workspace = helper.make_workspace()
        target = Path(cg.owner_marker_path(str(workspace["mount"] / "data"), "mega2"))
        payload = workspace["root"] / "marker-payload.json"
        payload.write_text(json.dumps({"project": "mega2", "role": "mega2"}), encoding="utf-8")
        target.symlink_to(payload)
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.check_mount_groups_exclusive(workspace["freeze_manifest"])
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertIn(target.name, ctx.exception.message)
        self.assertTrue(target.is_symlink())
        target.unlink()
        target.mkdir()
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.check_mount_groups_exclusive(workspace["freeze_manifest"])
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertIn(target.name, ctx.exception.message)
        self.assertTrue(target.is_dir())

    def test_dl143_phase1_freeze_refuses_a_marker_payload_that_contradicts_its_name(self):
        helper = self._helper()
        wrong_role = helper.make_workspace()
        marker = self._canonical_marker(
            wrong_role["mount"] / "data", "mega2", overrides={"role": "postgres"},
        )
        before = wrong_role["manifest"].read_text(encoding="utf-8")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.run_phase1_freeze(**helper.freeze_kwargs(wrong_role, helper.docker(), helper.pg()))
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertIn(marker.name, ctx.exception.message)
        self.assertEqual(wrong_role["manifest"].read_text(encoding="utf-8"), before)
        self.assertFalse(mg.freeze_state_path(wrong_role["authority"]).exists())
        wrong_path = helper.make_workspace()
        other = wrong_path["root"] / "elsewhere"
        other.mkdir()
        moved = self._canonical_marker(
            wrong_path["mount"] / "data", "mega2", overrides={"realpath": str(other)},
        )
        before = wrong_path["manifest"].read_text(encoding="utf-8")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.run_phase1_freeze(**helper.freeze_kwargs(wrong_path, helper.docker(), helper.pg()))
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertIn(moved.name, ctx.exception.message)
        self.assertEqual(wrong_path["manifest"].read_text(encoding="utf-8"), before)
        self.assertFalse(mg.freeze_state_path(wrong_path["authority"]).exists())
        absent = helper.make_workspace()
        nameless = self._canonical_marker(
            absent["mount"] / "data", "mega2", overrides={"realpath": None},
        )
        before = absent["manifest"].read_text(encoding="utf-8")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.run_phase1_freeze(**helper.freeze_kwargs(absent, helper.docker(), helper.pg()))
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertIn(nameless.name, ctx.exception.message)
        self.assertEqual(absent["manifest"].read_text(encoding="utf-8"), before)
        self.assertFalse(mg.freeze_state_path(absent["authority"]).exists())

    def test_dl143_phase1_freeze_honours_a_declared_bind_role(self):
        helper = self._helper()
        good = helper.make_workspace()
        good["freeze_manifest"]["binds"][0]["role"] = "mega2"
        good["freeze_manifest"]["binds"][1]["role"] = "rustfs"
        self._canonical_marker(good["mount"] / "data", "mega2")
        self._canonical_marker(good["mount"] / "rustfs", "rustfs")
        proof = mg.check_mount_groups_exclusive(good["freeze_manifest"])
        self.assertEqual(proof["foreign"], [])
        result = mg.run_phase1_freeze(**helper.freeze_kwargs(good, helper.docker(), helper.pg()))
        self.assertEqual(result["state"]["stage"], "phase1")
        bad = helper.make_workspace()
        bad["freeze_manifest"]["binds"][1]["role"] = "rustfs"
        wrong = self._canonical_marker(bad["mount"] / "rustfs", "postgres")
        before = bad["manifest"].read_text(encoding="utf-8")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.run_phase1_freeze(**helper.freeze_kwargs(bad, helper.docker(), helper.pg()))
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertIn(wrong.name, ctx.exception.message)
        self.assertEqual(bad["manifest"].read_text(encoding="utf-8"), before)
        self.assertFalse(mg.freeze_state_path(bad["authority"]).exists())
