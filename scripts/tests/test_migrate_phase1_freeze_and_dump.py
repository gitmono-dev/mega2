"""DL-68: Canonical (3)-(5) records, rollback compose, three-field barrier and group-internal Phase 1 rename."""
import fcntl
import hashlib
import io
import json
import os
import plistlib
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
from deploy_local.py import updater as upd
from deploy_local.py import platform_probe as pp
from deploy_local.py import compose_gen as cg
from _darwin_fixture import use_fixture_darwin_etc

CONTROL_ROLES = ("mega2_admin", "mega2_export")
MANAGED_ROLES = ("mega2_app", "views_app")
MANAGED_DBS = ("mega2", "views")
UNRELATED_DB = "unrelated"


KNOWN_IMAGES = set(mf.DEFAULT_DEPLOY_IMAGES.values())
PREIMAGE = {field: None for field in mg._PREIMAGE_FIELDS}
PREIMAGE["orig_managed_db_settings"] = []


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
        # Compose stamps the service label on every container; br.service_snapshot
        # takes the service identity from it.  No project label: these stacks
        # carry no legacy compose evidence for the manifest-less adoption probe.
        "Config": {"Image": "mega2:" + name, "Labels": {"com.docker.compose.service": name}},
        "State": {
            "Status": "running" if running else "exited",
            "Running": running,
            "ExitCode": 0,
            "StartedAt": "2026-12-17T00:00:00Z",
        },
        "HostConfig": {"RestartPolicy": {"Name": policy, "MaximumRetryCount": 0}},
        "RestartCount": 0,
    }


def service_tuple(name):
    return {
        "service": name,
        "existed": True,
        "cid": "cid-" + name,
        "image_ref": "mega2:" + name,
        "image_id": "sha256:" + name,
        "repo_digests": ["mega2@sha256:" + name],
        "rollback_tag": "mega2-rollback/mega2/tx-1:" + name,
        "rendered_compose_sha256": "1" * 64,
        "was_running": True,
        "restart_policy": "unless-stopped",
        "max_retry_count": 0,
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


class AnchoredAuthorityDocker:
    """Label-anchored Docker evidence for the settled R2F write-authority contract.

    Answers the authority container/volume inspects with `mf.expected_labels`,
    reports empty successful image/container/volume listings, records every
    call, and delegates anything else to an optional inner fake.
    """

    def __init__(self, authority_root, deployment_id, project="mega2", inner=None):
        self.authority_root = str(authority_root)
        self.deployment_id = str(deployment_id)
        self.project = str(project)
        self.inner = inner
        self.authority_calls = []

    def _labels(self):
        return mf.expected_labels(self.project, self.deployment_id, self.authority_root)

    def authority_answer(self, args):
        name = mf.AUTH_NAME_PREFIX + self.project
        if args[:1] == ("inspect",) and args and args[-1] == name:
            return 0, json.dumps([{
                "Id": "a" * 64,
                "Config": {"Labels": self._labels()},
                "State": {"Running": True},
                "HostConfig": {"RestartPolicy": {"Name": "always"}},
                "Mounts": [{"Type": "volume", "Name": name, "Destination": mf.PIN_MOUNT_TARGET, "RW": False}],
            }]), ""
        if args[:2] == ("volume", "inspect") and args[-1] == name:
            return 0, json.dumps([{"Name": name, "Labels": self._labels()}]), ""
        if args[:1] in (("images",), ("ps",)) or args[:2] in (("image", "ls"), ("container", "ls"), ("volume", "ls")):
            return 0, "", ""
        return None

    def run(self, *args):
        args = tuple(args[0]) if len(args) == 1 and isinstance(args[0], (list, tuple)) else tuple(args)
        answer = self.authority_answer(args)
        if answer is not None:
            self.authority_calls.append(args)
            return answer
        if self.inner is not None:
            return self.inner.run(*args)
        return 1, "", "Error: No such object: %s" % (args[-1] if args else "")

    def __getattr__(self, name):
        inner = self.__dict__.get("inner")
        if inner is None:
            raise AttributeError(name)
        return getattr(inner, name)


def provision_write_authority(testcase, authority_root, deployment_id, project="mega2", inner=None):
    """Give one test a private local authority record plus anchored Docker evidence."""
    if Path(str(authority_root)).parent.name == "secrets":
        # Production layout `<deploy>/secrets/<project>`: the record lives in
        # `<deploy>/.mega2-local-authority`, so roots never share one record.
        if not getattr(testcase, "_local_authority_env_cleared", False):
            testcase.enterContext(mock.patch.dict(os.environ))
            os.environ.pop("MEGA2_LOCAL_AUTHORITY_DIR", None)
            testcase._local_authority_env_cleared = True
        local = None
    else:
        local = getattr(testcase, "_local_authority_dir", None)
    if local is None and Path(str(authority_root)).parent.name != "secrets":
        local = Path(tempfile.mkdtemp(dir=os.environ.get("TMPDIR")))
        testcase.addCleanup(shutil.rmtree, local, True)
        testcase.enterContext(mock.patch.dict(os.environ, {"MEGA2_LOCAL_AUTHORITY_DIR": str(local)}))
        testcase._local_authority_dir = local
    docker = AnchoredAuthorityDocker(authority_root, deployment_id, project=project, inner=inner)
    mf.establish_local_authority_record(deployment_id, project, str(authority_root), docker)
    return docker


class FakeDocker:
    """DockerClient-shaped fake: `run` takes separate strings and rejects unknown images."""

    def __init__(self, containers=None):
        self.containers = {name: json.loads(json.dumps(doc)) for name, doc in (containers or {}).items()}
        self.volumes = {}
        self.images = {name: {"Id": "sha256:" + name, "RepoDigests": ["mega2@sha256:" + name]} for name in self.containers}
        for ref in KNOWN_IMAGES:
            self.images[ref] = {"Id": "sha256:" + ref, "RepoDigests": [ref + "@sha256:anchor"]}
        self.calls = []
        self.tags = {}
        self.missing_digests = set()
        self.fail_tag = False
        self._cid_seq = 0

    def _key(self, target):
        if target in self.containers:
            return target
        for name, doc in self.containers.items():
            if str(doc.get("Id") or "") == target:
                return name
        return None

    def _image_known(self, image):
        text = str(image or "")
        if text in self.images or text in KNOWN_IMAGES:
            return True
        if text.startswith("sha256:"):
            bare = text[len("sha256:"):]
            if bare in self.images or bare in KNOWN_IMAGES:
                return True
            for doc in list(self.images.values()) + list(self.containers.values()):
                if str(doc.get("Id") or "") == text or str(doc.get("Image") or "") == text:
                    return True
        return False

    def _next_cid(self):
        self._cid_seq += 1
        return "%064x" % self._cid_seq

    def _run_image(self, argv):
        if "/bin/sh" in argv:
            index = argv.index("/bin/sh")
            if index + 1 < len(argv):
                return argv[index + 1]
        return argv[-1] if argv else ""

    def orphan_freeze_tags(self):
        return []

    @staticmethod
    def _matches_filters(argv, labels):
        labels = labels or {}
        for index, item in enumerate(argv[:-1]):
            if item != "--filter":
                continue
            spec = argv[index + 1]
            if not spec.startswith("label="):
                return False
            key, sep, value = spec[len("label="):].partition("=")
            if key not in labels or (sep and labels.get(key) != value):
                return False
        return True

    def seed_anchors(self, authority_root, deployment_id="dep-0001", project="mega2"):
        labels = {
            mf.LABEL_DEPLOYMENT_ID: deployment_id,
            mf.LABEL_AUTHORITY_ROOT: str(authority_root),
            mf.LABEL_PROJECT: project,
            mf.LABEL_SCHEMA: "1",
        }
        name = "mega2-auth-" + project
        self.volumes[name] = {"Name": name, "Labels": dict(labels)}
        self.containers[name] = {
            "Name": "/" + name,
            "Id": "a" * 64,
            "Image": "sha256:nginx:stable-alpine",
            "Config": {"Image": "nginx:stable-alpine", "Labels": dict(labels)},
            "State": {"Status": "running", "Running": True, "ExitCode": 0},
            "HostConfig": {"RestartPolicy": {"Name": "always", "MaximumRetryCount": 0}},
            "RestartCount": 0,
            "Mounts": [{"Type": "volume", "Name": name, "Destination": "/var/run/mega2-authority-pin", "RW": False}],
        }

    def run(self, *args):
        if len(args) == 1 and isinstance(args[0], (list, tuple)):
            raise AssertionError("DockerClient.run expects separate arguments, got a list")
        argv = [str(part) for part in args]
        self.calls.append(list(argv))
        if argv[:3] == ["inspect", "--type", "container"] and len(argv) == 4:
            # manifest.inspect_object pins the object type; answer it like a bare container inspect.
            argv = ["inspect", argv[3]]
        command = argv[0]
        if command == "inspect" and len(argv) == 2:
            key = self._key(argv[1])
            if key is None:
                return 1, "", "no such container: %s" % argv[1]
            return 0, json.dumps([self.containers[key]]), ""
        if command == "images" and argv[1:2] == ["--format"]:
            # manifest's residual/owned tag scans list every local repository:tag.
            refs = "\n".join(sorted(self.tags))
            return 0, refs + ("\n" if refs else ""), ""
        if command == "ps":
            # `--filter label=k=v` (the legacy compose probe) only lists matching containers.
            names = "\n".join(
                name for name in sorted(self.containers)
                if self._matches_filters(argv, (self.containers[name].get("Config") or {}).get("Labels"))
            )
            return 0, names + ("\n" if names else ""), ""
        if command == "volume" and argv[1:2] == ["ls"]:
            # manifest's legacy compose-volume probe lists volumes by label filter.
            names = [name for name, doc in sorted(self.volumes.items()) if self._matches_filters(argv, doc.get("Labels"))]
            listing = "\n".join(names)
            return 0, listing + ("\n" if listing else ""), ""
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
        if command == "run" and "--rm" in argv and "--name" not in argv:
            image = self._run_image(argv)
            if not self._image_known(image):
                return 125, "", "Unable to find image '%s' locally" % image
            return 0, "", ""
        if command == "run" and "--name" in argv:
            image = self._run_image(argv)
            if not self._image_known(image):
                return 125, "", "Unable to find image '%s' locally" % image
            name = argv[argv.index("--name") + 1]
            cid = self._next_cid()
            labels = {}
            for index, item in enumerate(argv):
                if item == "--label" and index + 1 < len(argv):
                    key, _, value = argv[index + 1].partition("=")
                    labels[key] = value
            mounts = []
            if name.startswith("mega2-auth-"):
                self.volumes.setdefault(name, {"Name": name, "Labels": labels})
                mounts.append({"Type": "volume", "Name": name, "Destination": "/var/run/mega2-authority-pin", "RW": False})
            self.containers[name] = {
                "Name": "/" + name,
                "Id": cid,
                "Image": image,
                "Config": {"Image": image, "Labels": labels},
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
            if self.fail_tag:
                return 1, "", "tag failed"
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
            ref = argv[2]
            if ref in self.missing_digests:
                return 0, json.dumps([{"Id": ref, "RepoDigests": []}]), ""
            if ref in self.images:
                return 0, json.dumps([self.images[ref]]), ""
            if str(ref).startswith("sha256:"):
                return 0, json.dumps([{"Id": ref, "RepoDigests": ["mega2@%s" % ref]}]), ""
            return 1, "", "no such image: %s" % ref
        if command == "start":
            key = self._key(argv[-1])
            if key is None:
                return 1, "", "no such container: %s" % argv[-1]
            self.containers[key]["State"]["Running"] = True
            self.containers[key]["State"]["Status"] = "running"
            return 0, "", ""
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
    allowed = set(CONTROL_ROLES)
    return [{"role": role, "ok": role in allowed} for role in roles]


class Phase1FreezeTests(unittest.TestCase):
    def make_workspace(self, *, anchors=True):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        root = Path(holder.name)
        use_fixture_darwin_etc(self, mg, root / "darwin-etc")
        # Production layout `<deploy>/secrets/<project>`: each workspace keeps its
        # own `<deploy>/.mega2-local-authority` record.
        authority = root / "secrets" / "mega2"
        authority.mkdir(parents=True)
        os.chmod(authority, 0o700)
        manifest = write_manifest(authority)
        if anchors:
            provision_write_authority(self, authority, "dep-0001")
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
            "deployment_id": "dep-0001",
            "generation": 3,
            "mount_groups": {str(mount): ["data", "rustfs"]},
            "binds": [
                {"mount": str(mount), "src_path": str(mount / "data")},
                {"mount": str(mount), "src_path": str(mount / "rustfs")},
            ],
            "ports": {"mega2": 9000},
            "services": [service_tuple("mega2"), service_tuple("redis"), {
                **service_tuple("website"),
                "existed": False,
                "cid": "",
                "image_ref": "",
                "image_id": "",
                "repo_digests": [],
                "rollback_tag": "",
                "rendered_compose_sha256": "",
                "was_running": False,
                "restart_policy": "",
            }],
            "external_pg": {
                "managed_dbs": list(MANAGED_DBS),
                "managed_roles": list(MANAGED_ROLES),
                "control_roles": list(CONTROL_ROLES),
                "lock_state": {
                    "apply_order": ["mega2", "views"],
                    "lock_phase": "unmodified",
                    "maintenance_db": "postgres",
                    "databases": {
                        "mega2": dict(PREIMAGE),
                        "views": dict(PREIMAGE),
                    },
                },
            },
        }
        workspace = {
            "root": root, "authority": authority, "manifest": manifest, "mega2_root": mega2_root,
            "mount": mount, "freeze_manifest": freeze_manifest, "layers": layers, "runs": runs,
        }
        if anchors:
            workspace["anchors"] = True
        return workspace

    def class_a_host(self, workspace, *, vifs=False):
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
                return (0, "/usr/sbin/vifs\n" if vifs else "/sbin/launchd\n", "")
            if text == "pgrep -x vifs":
                return (0, "42\n", "") if vifs else (1, "", "")
            return (1, "", "unsupported")

        return FakeHost(answer)

    def pg(self):
        return FakePg([
            ("FROM pg_prepared_xacts", [{"pending": 0}]),
            ("has_database_privilege(r.rolname, %s, 'CONNECT') AS ok", connect_rows),
        ])

    def docker(self, workspace=None, *, anchors=True):
        docker = FakeDocker(containers={
            "mega2": container_doc("mega2", image_id="sha256:mega2"),
            "redis": container_doc("redis", image_id="sha256:redis", policy="no"),
        })
        if anchors and workspace is not None:
            docker.seed_anchors(workspace["authority"])
        return docker

    def freeze_kwargs(self, workspace, docker, pg, **overrides):
        kwargs = {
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
            "control_roles": list(CONTROL_ROLES),
            "mega2_root": str(workspace["mega2_root"]),
            "system": "Darwin",
            "host": self.class_a_host(workspace),
            "fstab_path": str(workspace["root"] / "absent-fstab"),
            "layers": [str(workspace["layers"])],
            "extra_roots": [str(workspace["runs"])],
        }
        kwargs.update(overrides)
        return kwargs

    def test_dl68_phase1_freezes_with_the_0600_eleven_field_state(self):
        workspace = self.make_workspace()
        os.chmod(workspace["mega2_root"], 0o750)
        result = mg.run_phase1_freeze(**self.freeze_kwargs(workspace, self.docker(workspace), self.pg()))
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
        self.assertFalse(state["fstab"]["existed"])
        self.assertEqual(state["fstab"]["type"], "absent")
        self.assertEqual(result["state"]["tx_id"], "tx-1")
        self.assertEqual(result["class_a"]["stage"], "class-a-precheck")
        self.assertEqual(stat.S_IMODE(os.stat(workspace["mega2_root"]).st_mode), 0o750)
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
            mg.run_phase1_freeze(**self.freeze_kwargs(workspace, self.docker(workspace), self.pg()))
        self.assertIn(ctx.exception.code, ("AUTHORITY_STATE_BLOCKED", "FREEZE_RESIDUAL_PRESENT"))
        self.assertEqual(state_path.read_text(encoding="utf-8"), before)

    def test_dl68_tags_every_existing_container_before_the_stop(self):
        workspace = self.make_workspace()
        docker = self.docker(workspace)
        result = mg.run_phase1_freeze(**self.freeze_kwargs(workspace, docker, self.pg()))
        tag_calls = [argv for argv in docker.calls if argv[0] == "tag"]
        self.assertEqual(
            sorted(argv[2] for argv in tag_calls),
            sorted([mg.freeze_rollback_tag("tx-1", "mega2"), mg.freeze_rollback_tag("tx-1", "redis")]),
        )
        self.assertTrue(all(argv[1].startswith("sha256:") for argv in tag_calls))
        self.assertTrue(all(argv[2].startswith("mega2-rollback/mega2/") for argv in tag_calls))
        self.assertEqual(mg.freeze_rollback_tag("tx-1", "redis"), "mega2-rollback/mega2/tx-1:redis")
        self.assertEqual(sorted(result["tags"]), ["mega2", "redis"])
        self.assertFalse([argv for argv in tag_calls if ":latest" in argv[2]])
        stop_index = min(index for index, argv in enumerate(docker.calls) if argv[0] == "stop")
        last_tag = max(index for index, argv in enumerate(docker.calls) if argv[0] == "tag")
        self.assertLess(last_tag, stop_index)
        self.assertEqual(sorted(argv[-1] for argv in docker.calls if argv[0] == "stop" and argv[-1].startswith("cid-")), ["cid-mega2", "cid-redis"])
        self.assertEqual(
            sorted(argv[-1] for argv in docker.calls if argv[0] == "update"),
            ["cid-mega2", "cid-redis"],
        )
        self.assertTrue(all(argv[-1] in ("cid-mega2", "cid-redis") for argv in docker.calls if argv[0] == "stop"))
        self.assertIn(["inspect", "cid-mega2"], docker.calls)
        self.assertIn(["inspect", "cid-redis"], docker.calls)

    def test_dl68_rollback_compose_pins_rollback_tags_never_latest(self):
        workspace = self.make_workspace()
        result = mg.run_phase1_freeze(**self.freeze_kwargs(workspace, self.docker(workspace), self.pg()))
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
        docker = self.docker(workspace)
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
        blocked = self.docker(fresh)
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
        partial_docker = self.docker(partial)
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
        result = mg.run_phase1_freeze(**self.freeze_kwargs(workspace, self.docker(workspace), self.pg()))
        frozen_data = mount / ".mega2-frozen-tx-1-data"
        frozen_rustfs = mount / ".mega2-frozen-tx-1-rustfs"
        self.assertFalse((mount / "data").exists())
        self.assertTrue(frozen_data.is_dir())
        self.assertTrue(frozen_rustfs.is_dir())
        self.assertEqual(sorted(entry["mount"] for entry in result["renamed"]), [str(mount), str(mount)])
        (mount / "data").mkdir()
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.freeze_phase1_renames(workspace["freeze_manifest"], "tx-1")
        self.assertEqual(ctx.exception.code, "FREEZE_RENAME_COLLISION")
        self.assertTrue((mount / "data").is_dir())
        self.assertTrue(frozen_data.is_dir())
        blocked = self.make_workspace()
        (blocked["mount"] / ".mega2-frozen-tx-1-rustfs").mkdir()
        before = blocked["manifest"].read_text(encoding="utf-8")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.run_phase1_freeze(**self.freeze_kwargs(blocked, self.docker(blocked), self.pg()))
        self.assertEqual(ctx.exception.code, "FREEZE_RENAME_COLLISION")
        self.assertEqual(blocked["manifest"].read_text(encoding="utf-8"), before)
        self.assertTrue((blocked["mount"] / "data").is_dir())

    def test_dl68_authority_double_anchor_marks_the_freeze_intent(self):
        workspace = self.make_workspace()
        result = mg.run_phase1_freeze(**self.freeze_kwargs(workspace, self.docker(workspace), self.pg()))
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
            docker=self.docker(workspace), project="mega2",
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
            mg.run_phase1_freeze(**self.freeze_kwargs(workspace, self.docker(workspace), self.pg()))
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
            mg.run_phase1_freeze(**self.freeze_kwargs(workspace, self.docker(workspace), pending))
        self.assertEqual(ctx.exception.code, "EXTERNAL_PG_PREPARED_XACTS_PRESENT")
        self.assertEqual(workspace["manifest"].read_text(encoding="utf-8"), before)
        self.assertFalse(mg.freeze_state_path(workspace["authority"]).exists())
        busy = self.make_workspace()
        with self.assertRaises(mg.MigrateError) as caught:
            mg.run_phase1_freeze(**self.freeze_kwargs(
                busy, self.docker(busy), self.pg(), host=self.class_a_host(busy, vifs=True),
            ))
        self.assertEqual(caught.exception.code, "FSTAB_LOCK_BUSY")
        self.assertFalse(mg.freeze_state_path(busy["authority"]).exists())

    def test_dl68_prepared_and_compose_precede_stop(self):
        workspace = self.make_workspace()
        docker = self.docker(workspace)
        original = docker.run

        def checked(*args):
            command = args[0]
            if command == "stop" and str(args[-1]).startswith("cid-"):
                path = mg.freeze_state_path(workspace["authority"])
                self.assertTrue(path.is_file())
                self.assertIn(json.loads(path.read_text(encoding="utf-8"))["stage"], ("compose", "revoking", "revoked"))
                self.assertTrue(br.rollback_compose_path(workspace["authority"], "tx-1").is_file())
            return original(*args)

        docker.run = checked
        result = mg.run_phase1_freeze(**self.freeze_kwargs(workspace, docker, self.pg()))
        self.assertEqual(result["state"]["stage"], "phase1")

    def test_dl68_adoption_and_utf8_manifest_hash(self):
        workspace = self.make_workspace(anchors=False)
        workspace["manifest"].unlink()
        workspace["freeze_manifest"]["generation"] = 0
        docker = self.docker(workspace, anchors=False)
        result = mg.run_phase1_freeze(**self.freeze_kwargs(workspace, docker, self.pg()))
        document = json.loads(workspace["manifest"].read_text(encoding="utf-8"))
        self.assertTrue(document["deployment_id"])
        self.assertEqual(document["challenge_state"], "cutover-frozen")
        artifact = workspace["mega2_root"] / br.AUTHORITY_ARTIFACT
        self.assertTrue(artifact.is_file())
        signature = json.loads(artifact.read_text(encoding="utf-8"))
        committed = workspace["manifest"].read_bytes()
        self.assertEqual(signature["manifest_sha256"], hashlib.sha256(committed).hexdigest())
        persisted = json.loads(mg.freeze_state_path(workspace["authority"]).read_text(encoding="utf-8"))
        self.assertEqual(persisted["stage"], "phase1")
        self.assertEqual(persisted["deployment_id"], document["deployment_id"])

    def test_dl68_adoption_waits_for_every_read_only_refusal(self):
        def foreign(workspace, kwargs):
            (workspace["mount"] / "foreign").write_text("shared\n", encoding="utf-8")

        def pending(workspace, kwargs):
            kwargs["pg"] = FakePg([("FROM pg_prepared_xacts", [{"pending": 1}])])

        def inventory(workspace, kwargs):
            kwargs["containers"]["redis"] = None

        def digest(workspace, kwargs):
            kwargs["rendered_compose_sha256"] = {"mega2": "1" * 64}

        for change, code in (
            (foreign, "STORAGE_FENCE_UNPROVABLE"), (pending, "EXTERNAL_PG_PREPARED_XACTS_PRESENT"),
            (inventory, "FREEZE_INVENTORY_MISMATCH"), (digest, "FREEZE_SERVICE_INCOMPLETE"),
        ):
            workspace = self.make_workspace(anchors=False)
            workspace["manifest"].unlink()
            workspace["freeze_manifest"]["generation"] = 0
            docker = self.docker(workspace, anchors=False)
            kwargs = self.freeze_kwargs(workspace, docker, self.pg())
            change(workspace, kwargs)
            with self.assertRaises(mg.MigrateError) as ctx:
                mg.run_phase1_freeze(**kwargs)
            self.assertEqual(ctx.exception.code, code)
            self.assertFalse(workspace["manifest"].exists(), code)
            self.assertFalse(mg.freeze_state_path(workspace["authority"]).exists())
            self.assertFalse([name for name in docker.volumes if name.startswith("mega2-auth-")], code)
            self.assertFalse([name for name in docker.containers if name.startswith("mega2-auth-")], code)

    def test_dl68_every_completed_rename_is_durable_before_the_next(self):
        for crash_at in (1, 2, 3):
            workspace = self.make_workspace()
            real, calls = mg._rename_noreplace, []

            def rename(src, target):
                calls.append(src)
                if len(calls) == crash_at:
                    raise KeyboardInterrupt("power loss")
                real(src, target)

            real_persist = mg._persist

            def persist(root, document, stage):
                if stage == "phase1" and crash_at == 3:
                    raise KeyboardInterrupt("power loss")
                return real_persist(root, document, stage)

            with mock.patch.object(mg, "_rename_noreplace", rename), mock.patch.object(mg, "_persist", persist), \
                    self.assertRaises(KeyboardInterrupt):
                mg.run_phase1_freeze(**self.freeze_kwargs(workspace, self.docker(workspace), self.pg()))
            state = json.loads(mg.freeze_state_path(workspace["authority"]).read_text(encoding="utf-8"))
            self.assertEqual(len(state.get("renamed") or ()), crash_at - 1)
            self.assertEqual([item["src"] for item in mg.reconcile_planned_renames(state)], calls[:crash_at - 1])
            # A crash after the rename but before its record is read from the disk.
            state["renamed"] = []
            found = mg.reconcile_planned_renames(state)
            self.assertEqual([item["src"] for item in found], calls[:crash_at - 1])
            mg.restore_frozen_renames(found)
            for name in ("data", "rustfs"):
                self.assertTrue((workspace["mount"] / name).is_dir())

    def test_dl68_a_running_unfreeze_blocks_the_freeze(self):
        workspace = self.make_workspace()
        held = upd.acquire_dual_lock("mega2", authority_root=workspace["authority"])
        docker = self.docker(workspace)
        before = workspace["manifest"].read_bytes()
        try:
            with self.assertRaises(mg.MigrateError) as ctx:
                mg.run_phase1_freeze(**self.freeze_kwargs(workspace, docker, self.pg()))
        finally:
            upd.release_dual_lock(held)
        self.assertEqual(ctx.exception.code, "AUTHORITY_LOCK_BUSY")
        self.assertEqual(workspace["manifest"].read_bytes(), before)
        self.assertFalse([name for name in docker.containers if name.startswith("mega2-lock-")])

    def test_dl68_rollback_tags_carry_the_project(self):
        tag = mg.freeze_rollback_tag("tx-1", "mega2", "acme")
        self.assertEqual(tag, "mega2-rollback/acme/tx-1:mega2")
        document = {"project": "acme", "services": {"mega2": {"existed": True, "rollback_tag": tag, "image_id": "sha256:a"}}}
        self.assertEqual(mg.owned_rollback_tags(document, "tx-1"), {"mega2": tag})
        text = mg.render_freeze_rollback_compose("tx-1", document["services"])
        self.assertEqual(mg.validate_freeze_rollback_compose(document, "tx-1", text), {"mega2": tag})
        with self.assertRaises(mg.MigrateError):
            mg.owned_rollback_tags(dict(document, project="mega2"), "tx-1")

    def test_dl68_scope_and_atomic_rename(self):
        workspace = self.make_workspace()
        workspace["freeze_manifest"]["external_pg"]["lock_state"]["apply_order"] = ["mega2"]
        with self.assertRaises(mg.MigrateError) as caught:
            mg.run_phase1_freeze(**self.freeze_kwargs(workspace, self.docker(workspace), self.pg()))
        self.assertIn(caught.exception.code, ("FREEZE_STATE_PG_LOCK", "FREEZE_MANIFEST_DUPLICATE"))
        self.assertFalse(mg.freeze_state_path(workspace["authority"]).exists())
        other = self.make_workspace()
        source = other["root"] / "source"
        source.mkdir()
        target = other["root"] / "target"
        mg._rename_noreplace(str(source), str(target))
        self.assertTrue(target.is_dir())
        self.assertFalse(source.exists())
        source.mkdir()
        with self.assertRaises(mg.MigrateError) as collision:
            mg._rename_noreplace(str(source), str(target))
        self.assertEqual(collision.exception.code, "FREEZE_RENAME_COLLISION")
        self.assertTrue(source.is_dir())
        self.assertTrue(target.is_dir())

    def test_dl68_missing_anchors_and_live_inventory_are_refused(self):
        workspace = self.make_workspace()
        before = workspace["manifest"].read_text(encoding="utf-8")
        with self.assertRaises(mg.MigrateError) as missing:
            mg.run_phase1_freeze(**self.freeze_kwargs(workspace, self.docker(workspace, anchors=False), self.pg()))
        self.assertEqual(missing.exception.code, "AUTHORITY_CONFLICT")
        self.assertEqual(workspace["manifest"].read_text(encoding="utf-8"), before)
        self.assertFalse(mg.freeze_state_path(workspace["authority"]).exists())
        escaped = self.make_workspace()
        docker = self.docker(escaped)
        kwargs = self.freeze_kwargs(escaped, docker, self.pg())
        kwargs["containers"]["redis"] = None
        with self.assertRaises(mg.MigrateError) as live:
            mg.run_phase1_freeze(**kwargs)
        self.assertEqual(live.exception.code, "FREEZE_INVENTORY_MISMATCH")
        self.assertTrue(docker.containers["redis"]["State"]["Running"])
        self.assertFalse(mg.freeze_state_path(escaped["authority"]).exists())

    def test_dl68_mount_coverage_and_stale_preflight_are_refused(self):
        workspace = self.make_workspace()
        workspace["freeze_manifest"]["binds"].pop()
        with self.assertRaises(mg.MigrateError) as omitted:
            mg.run_phase1_freeze(**self.freeze_kwargs(workspace, self.docker(workspace), self.pg()))
        self.assertEqual(omitted.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertTrue((workspace["mount"] / "rustfs").is_dir())
        self.assertFalse(mg.freeze_state_path(workspace["authority"]).exists())
        grouped = self.make_workspace()
        extra = grouped["root"] / "mp2"
        extra.mkdir()
        (extra / "logs").mkdir()
        grouped["freeze_manifest"]["mount_groups"][str(extra)] = ["logs"]
        with self.assertRaises(mg.MigrateError) as second:
            mg.run_phase1_freeze(**self.freeze_kwargs(grouped, self.docker(grouped), self.pg()))
        self.assertEqual(second.exception.code, "STORAGE_FENCE_UNPROVABLE")
        stale = self.make_workspace()
        stale["freeze_manifest"]["deployment_id"] = "other"
        stale["freeze_manifest"]["generation"] = 999
        with self.assertRaises(mg.MigrateError) as identity:
            mg.run_phase1_freeze(**self.freeze_kwargs(stale, self.docker(stale), self.pg(), control_roles=[]))
        self.assertIn(identity.exception.code, ("FREEZE_MANIFEST_IDENTITY", "FREEZE_STATE_PG_LOCK"))
        incomplete = self.make_workspace()
        del incomplete["freeze_manifest"]["external_pg"]["lock_state"]["databases"]["mega2"]["orig_datacl"]
        with self.assertRaises(mg.MigrateError) as preimage:
            mg.run_phase1_freeze(**self.freeze_kwargs(incomplete, self.docker(incomplete), self.pg()))
        self.assertEqual(preimage.exception.code, "FREEZE_MANIFEST_INCOMPLETE")

    def test_dl68_live_lock_barrier_fields_and_image_failures(self):
        workspace = self.make_workspace()
        docker = self.docker(workspace)
        exists, start = mf.process_state(os.getpid())
        self.assertTrue(exists)
        self.assertTrue(start)
        owner = dict(mf.host_identity())
        owner.update({"pid": str(os.getpid()), "pid_starttime": str(start)})
        image = mf.resolve_anchor_image("mega2", mg.DockerCallAdapter(docker))
        handle = mf.acquire_lock("mega2", workspace["authority"], mg.DockerCallAdapter(docker), image, owner)
        try:
            with self.assertRaises(mf.AuthorityError) as held:
                mf.acquire_lock("mega2", workspace["authority"], mg.DockerCallAdapter(docker), image, owner)
            self.assertEqual(held.exception.code, "LOCK_HELD")
        finally:
            mf.release_lock(handle, mg.DockerCallAdapter(docker))
        mismatch = self.make_workspace()
        bad = self.docker(mismatch)
        original = bad.run

        def swapped(*args):
            rc, out, err = original(*args)
            if args and args[0] == "inspect" and args[-1] == "cid-mega2" and rc == 0:
                payload = json.loads(out)
                payload[0]["Id"] = "cid-other"
                return 0, json.dumps(payload), ""
            return rc, out, err

        bad.run = swapped
        with self.assertRaises(mg.MigrateError) as barrier:
            mg.run_phase1_freeze(**self.freeze_kwargs(mismatch, bad, self.pg()))
        self.assertIn(barrier.exception.code, ("BACKUP_BARRIER_OPEN", "FREEZE_INVENTORY_MISMATCH"))
        tagged = self.make_workspace()
        failing = self.docker(tagged)
        failing.fail_tag = True
        with self.assertRaises(mg.MigrateError) as tag:
            mg.run_phase1_freeze(**self.freeze_kwargs(tagged, failing, self.pg()))
        self.assertEqual(tag.exception.code, "ROLLBACK_TAG_FAILED")
        digest = self.make_workspace()
        bare = self.docker(digest)
        bare.missing_digests.add("sha256:mega2")
        with self.assertRaises(mg.MigrateError) as missing:
            mg.run_phase1_freeze(**self.freeze_kwargs(digest, bare, self.pg()))
        self.assertEqual(missing.exception.code, "ROLLBACK_IMAGE_MISSING")

    def test_dl68_anchor_pending_resumes_the_same_transaction(self):
        workspace = self.make_workspace()
        docker = self.docker(workspace)
        original = br.resign_authority_artifact

        def boom(*args, **kwargs):
            raise OSError("artifact publish failed")

        br.resign_authority_artifact = boom
        try:
            with self.assertRaises(OSError):
                mg.run_phase1_freeze(**self.freeze_kwargs(workspace, docker, self.pg()))
        finally:
            br.resign_authority_artifact = original
        state = json.loads(mg.freeze_state_path(workspace["authority"]).read_text(encoding="utf-8"))
        self.assertEqual(state["stage"], "anchor-pending")
        self.assertEqual(state["tx_id"], "tx-1")
        other = self.freeze_kwargs(workspace, self.docker(workspace), self.pg(), tx_id="tx-2")
        with self.assertRaises(mg.MigrateError) as blocked:
            mg.run_phase1_freeze(**other)
        self.assertIn(blocked.exception.code, ("FREEZE_RESIDUAL_PRESENT", "AUTHORITY_STATE_BLOCKED", "AUTHORITY_CONFLICT"))
        resumed = mg.run_phase1_freeze(**self.freeze_kwargs(workspace, docker, self.pg()))
        self.assertEqual(resumed["state"]["stage"], "phase1")
        self.assertTrue((workspace["mega2_root"] / br.AUTHORITY_ARTIFACT).is_file())

    def test_dl68_docker_adapter_forwards_separate_arguments(self):
        recorded = []

        class Client:
            def run(self, *args):
                recorded.append(list(args))
                return 0, "[]", ""

            def orphan_freeze_tags(self):
                return []

        adapter = mg.DockerCallAdapter(Client())
        adapter.run(["image", "inspect", "sha256:mega2"])
        adapter.run("tag", "sha256:mega2", "mega2-rollback/mega2/tx-1:mega2")
        self.assertEqual(recorded[0], ["image", "inspect", "sha256:mega2"])
        self.assertEqual(recorded[1], ["tag", "sha256:mega2", "mega2-rollback/mega2/tx-1:mega2"])
        self.assertEqual(adapter.orphan_freeze_tags(), [])

    def test_dl68_second_mount_group_is_renamed(self):
        workspace = self.make_workspace()
        extra = workspace["root"] / "mp2"
        extra.mkdir()
        (extra / "logs").mkdir()
        workspace["freeze_manifest"]["mount_groups"][str(extra)] = ["logs"]
        workspace["freeze_manifest"]["binds"].append({"mount": str(extra), "src_path": str(extra / "logs")})
        result = mg.run_phase1_freeze(**self.freeze_kwargs(workspace, self.docker(workspace), self.pg()))
        self.assertEqual(len(result["renamed"]), 3)
        self.assertTrue((extra / ".mega2-frozen-tx-1-logs").is_dir())
        self.assertFalse((extra / "logs").exists())
        self.assertFalse((workspace["mount"] / "data").exists())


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


class Phase1FreezeChildTests(unittest.TestCase):
    """DL-143: the unfreeze CLI is open post-127 and the rename keeps the owner marker."""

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

    def test_dl143_unfreeze_cli_is_open_post_127(self):
        """Post-127 the unfreeze gate is open: it asks for drivers instead of refusing as not enabled."""
        self.assertTrue(mg.MIGRATE_UNFREEZE_CLI_OPEN)
        self.assertTrue(mg.migrate_gate_state()["migrate unfreeze"])
        self.assertIsNone(mg.migrate_gate_refusal_code("migrate unfreeze"))
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(mg.migrate_cli(["unfreeze"], out=out, err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_DRIVERS_REQUIRED")
        self.assertNotIn("MIGRATE_UNFREEZE_NOT_YET_ENABLED", err.getvalue())
        self.assertEqual(out.getvalue(), "")
        script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        proc = subprocess.run(
            [str(script), "--non-interactive", "migrate", "unfreeze"],
            capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL, timeout=30,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("MIGRATE_DRIVERS_REQUIRED", proc.stderr)
        self.assertNotIn("MIGRATE_UNFREEZE_NOT_YET_ENABLED", proc.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)
        # The closed-gate mapping is still the intent-specific refusal when the gate is injected shut.
        with mock.patch.object(mg, "MIGRATE_UNFREEZE_CLI_OPEN", False):
            self.assertFalse(mg.migrate_gate_state()["migrate unfreeze"])
            out, err = io.StringIO(), io.StringIO()
            self.assertEqual(mg.migrate_cli(["unfreeze"], out=out, err=err), 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_UNFREEZE_NOT_YET_ENABLED")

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
        self.assertEqual(result["renamed"][0]["sibling_markers"], [marker.name])
        self.assertFalse(data.exists())
        self.assertTrue(frozen.is_dir())

    def test_dl143_phase1_freeze_keeps_canonical_owner_marker(self):
        helper = self._helper()
        workspace = helper.make_workspace()
        data_marker = self._canonical_marker(workspace["mount"] / "data", "mega2")
        rustfs_marker = self._canonical_marker(workspace["mount"] / "rustfs", "rustfs")
        before = {data_marker: data_marker.read_bytes(), rustfs_marker: rustfs_marker.read_bytes()}
        proof = mg.check_mount_groups_exclusive(workspace["freeze_manifest"])
        self.assertEqual(proof["foreign"], [])
        self.assertIn(data_marker.name, proof["entries"][str(workspace["mount"])])
        result = mg.run_phase1_freeze(**helper.freeze_kwargs(workspace, helper.docker(workspace), helper.pg()))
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
            mg.run_phase1_freeze(**helper.freeze_kwargs(workspace, helper.docker(workspace), helper.pg()))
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
            mg.run_phase1_freeze(**helper.freeze_kwargs(workspace, helper.docker(workspace), helper.pg()))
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
            mg.run_phase1_freeze(**helper.freeze_kwargs(wrong_role, helper.docker(wrong_role), helper.pg()))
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
            mg.run_phase1_freeze(**helper.freeze_kwargs(wrong_path, helper.docker(wrong_path), helper.pg()))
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
            mg.run_phase1_freeze(**helper.freeze_kwargs(absent, helper.docker(absent), helper.pg()))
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
        result = mg.run_phase1_freeze(**helper.freeze_kwargs(good, helper.docker(good), helper.pg()))
        self.assertEqual(result["state"]["stage"], "phase1")
        bad = helper.make_workspace()
        bad["freeze_manifest"]["binds"][1]["role"] = "rustfs"
        wrong = self._canonical_marker(bad["mount"] / "rustfs", "postgres")
        before = bad["manifest"].read_text(encoding="utf-8")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.run_phase1_freeze(**helper.freeze_kwargs(bad, helper.docker(bad), helper.pg()))
        self.assertEqual(ctx.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertIn(wrong.name, ctx.exception.message)
        self.assertEqual(bad["manifest"].read_text(encoding="utf-8"), before)
        self.assertFalse(mg.freeze_state_path(bad["authority"]).exists())


class MigrateCliEntryTests(unittest.TestCase):
    """GC-06: migrate helpers are reached from the real installer CLI."""

    def test_dl68_deploy_local_migrate_export_is_wired(self):
        script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        proc = subprocess.run(
            [str(script), *["migrate", "export", "--intent=cutover"]],
            capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL, timeout=30,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("CUTOVER_BUNDLE_REQUIRED", proc.stderr)
        self.assertNotIn("MIGRATE_CUTOVER_NOT_YET_ENABLED", proc.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)
        drill = subprocess.run(
            [str(script), *["--non-interactive", "migrate", "export", "--intent=drill"]],
            capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL, timeout=30,
        )
        self.assertEqual(drill.returncode, 2)
        self.assertIn("DRILL_CONSISTENT_SOURCE_REQUIRED", drill.stderr)
        self.assertNotIn("MIGRATE_EXPORT_NOT_YET_ENABLED", drill.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", drill.stderr)
        for argv, open_code, flag, closed_code in (
            (["export", "--intent=cutover"], "CUTOVER_BUNDLE_REQUIRED",
             "MIGRATE_CUTOVER_EXPORT_CLI_OPEN", "MIGRATE_CUTOVER_NOT_YET_ENABLED"),
            (["export", "--intent=drill"], "DRILL_CONSISTENT_SOURCE_REQUIRED",
             "MIGRATE_DRILL_EXPORT_CLI_OPEN", "MIGRATE_EXPORT_NOT_YET_ENABLED"),
        ):
            out, err = io.StringIO(), io.StringIO()
            self.assertEqual(mg.migrate_cli(argv, out=out, err=err), 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], open_code)
            self.assertNotIn(closed_code, err.getvalue())
            with mock.patch.object(mg, flag, False):
                out, err = io.StringIO(), io.StringIO()
                self.assertEqual(mg.migrate_cli(argv, out=out, err=err), 2)
                self.assertEqual(json.loads(err.getvalue())["error"]["code"], closed_code)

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
        self.assertEqual(proc.returncode, 2)
        self.assertIn("CUTOVER_BUNDLE_REQUIRED", proc.stderr)
        self.assertNotIn("MIGRATE_CUTOVER_NOT_YET_ENABLED", proc.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)
        drill = subprocess.run(
            [str(script), *["--non-interactive", "migrate", "export", "--intent=drill"]],
            capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL, timeout=30,
        )
        self.assertEqual(drill.returncode, 2)
        self.assertIn("DRILL_CONSISTENT_SOURCE_REQUIRED", drill.stderr)
        self.assertNotIn("MIGRATE_EXPORT_NOT_YET_ENABLED", drill.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", drill.stderr)
        for argv, open_code, flag, closed_code in (
            (["export", "--intent=cutover"], "CUTOVER_BUNDLE_REQUIRED",
             "MIGRATE_CUTOVER_EXPORT_CLI_OPEN", "MIGRATE_CUTOVER_NOT_YET_ENABLED"),
            (["export", "--intent=drill"], "DRILL_CONSISTENT_SOURCE_REQUIRED",
             "MIGRATE_DRILL_EXPORT_CLI_OPEN", "MIGRATE_EXPORT_NOT_YET_ENABLED"),
        ):
            out, err = io.StringIO(), io.StringIO()
            self.assertEqual(mg.migrate_cli(argv, out=out, err=err), 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], open_code)
            self.assertNotIn(closed_code, err.getvalue())
            with mock.patch.object(mg, flag, False):
                out, err = io.StringIO(), io.StringIO()
                self.assertEqual(mg.migrate_cli(argv, out=out, err=err), 2)
                self.assertEqual(json.loads(err.getvalue())["error"]["code"], closed_code)

    def test_dl143_deploy_local_migrate_unfreeze_is_wired(self):
        script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        proc = subprocess.run(
            [str(script), *["migrate", "unfreeze"]],
            capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL, timeout=30,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("MIGRATE_DRIVERS_REQUIRED", proc.stderr)
        self.assertNotIn("MIGRATE_UNFREEZE_NOT_YET_ENABLED", proc.stderr)
