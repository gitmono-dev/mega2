"""DL-15 tests: durable manifest v1, lock container and dual anchors."""

import hashlib
import io
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

CARD = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(CARD / "scripts"))
from deploy_local.py import app, manifest


def hexid(seed):
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


class FakeDocker:
    """Deterministic docker CLI double that records every argv."""

    def __init__(self):
        self.calls = []
        self.containers = {}
        self.volumes = {}
        self.images = {}
        self.shell = {}
        self.daemon_error = ""
        self.on_call = None
        self.responses = []
        self.counter = 0

    def next_id(self):
        self.counter += 1
        return hexid("fake-%d" % self.counter)

    def add_image(self, ref, image_id=None):
        image_id = image_id or self.next_id()
        self.images[ref] = {"Id": image_id, "RepoTags": [ref], "RepoDigests": []}
        return image_id

    def add_container(self, name, image="img:one", labels=None, running=True, mounts=None):
        cid = self.next_id()
        container = {
            "Id": cid,
            "Name": "/" + name,
            "Image": image,
            "Config": {"Image": image, "Labels": dict(labels or {})},
            "State": {"Running": running},
            "HostConfig": {"RestartPolicy": {"Name": "always"}},
            "Mounts": list(mounts or []),
        }
        self.containers[cid] = container
        return cid

    def find_container(self, ref):
        if ref in self.containers:
            return self.containers[ref]
        for container in self.containers.values():
            if container["Name"].lstrip("/") == ref:
                return container
        return None

    def find_image(self, ref):
        if ref in self.images:
            return self.images[ref]
        for image in self.images.values():
            if image["Id"] == ref:
                return image
            if ref in image.get("RepoTags", []) or ref in image.get("RepoDigests", []):
                return image
        return None

    def run(self, *args):
        args = tuple(str(a) for a in args)
        self.calls.append(args)
        if self.on_call is not None:
            self.on_call(args)
        for matcher, response in self.responses:
            if matcher(args):
                return response(args) if callable(response) else response
        if self.daemon_error:
            return 1, "", self.daemon_error
        if not args:
            return 1, "", "no args"
        if args == ("version", "--format", "{{.Server.Os}}/{{.Server.Arch}}"):
            return 0, "linux/amd64", ""
        if args[:2] == ("manifest", "inspect"):
            return 0, json.dumps({"Descriptor": {"digest": "sha256:" + hexid("anchor"),
                                                  "platform": {"os": "linux", "architecture": "amd64"}}}), ""
        if args == ("version", "--format", "{{.Server.Version}}"):
            return 0, "24.0.0", ""
        head = args[0]
        if head == "inspect":
            typed = len(args) >= 4 and args[1] == "--type" and args[2] == "container"
            ref = args[-1]
            container = self.find_container(ref)
            if container is not None:
                return 0, json.dumps([container]), ""
            if not typed:
                volume = self.volumes.get(ref)
                if volume is not None:
                    return 0, json.dumps([volume]), ""
                return 1, "", "Error: No such object: " + ref
            return 1, "", "Error: No such container: " + ref
        if head == "volume" and len(args) >= 2 and args[1] == "inspect":
            volume = self.volumes.get(args[2])
            if volume is None:
                return 1, "", "Error: No such volume: " + args[2]
            return 0, json.dumps([volume]), ""
        if head == "volume" and len(args) >= 2 and args[1] == "create":
            name = args[args.index("--name") + 1]
            labels = dict()
            for index, item in enumerate(args):
                if item == "--label":
                    key, _, value = args[index + 1].partition("=")
                    labels[key] = value
            self.volumes[name] = {"Name": name, "Labels": labels}
            return 0, name + "\n", ""
        if head == "image" and len(args) >= 2 and args[1] == "inspect":
            image = self.find_image(args[2])
            if image is None:
                return 1, "", "Error: No such image: " + args[2]
            return 0, json.dumps([image]), ""
        if head == "image" and len(args) >= 2 and args[1] == "tag":
            image = self.find_image(args[2])
            if image is None:
                return 1, "", "Error: No such image"
            target = dict(image)
            target["RepoTags"] = [args[3]]
            self.images[args[3]] = target
            return 0, "", ""
        if head == "image" and len(args) >= 2 and args[1] == "pull":
            self.images[args[2]] = {"Id": self.next_id(), "RepoTags": [args[2]], "RepoDigests": []}
            return 0, "", ""
        if head == "images":
            refs = []
            for image in self.images.values():
                refs.extend(image.get("RepoTags", []))
            return 0, "\n".join(refs) + ("\n" if refs else ""), ""
        if head == "run":
            return self.run_container(args)
        if head == "start":
            container = self.find_container(args[1])
            if container is None:
                return 1, "", "Error: No such container"
            container["State"]["Running"] = True
            return 0, args[1], ""
        if head == "rm":
            container = self.find_container(args[-1])
            if container is None:
                return 1, "", "Error: No such container"
            self.containers.pop(container["Id"], None)
            return 0, args[-1], ""
        if head == "volume" and len(args) >= 2 and args[1] == "ls":
            wanted = None
            for item in args:
                if item.startswith("label=com.docker.compose.project="):
                    wanted = item.split("=", 2)[2]
            names = []
            for name, volume in self.volumes.items():
                labels = volume.get("Labels") or {}
                if wanted is not None and labels.get("com.docker.compose.project") == wanted:
                    names.append(name)
            return 0, "\n".join(names) + ("\n" if names else ""), ""
        if head == "ps":
            wanted = None
            for item in args:
                if item.startswith("label=com.docker.compose.project="):
                    wanted = item.split("=", 2)[2]
            ids = []
            for container in self.containers.values():
                labels = container["Config"]["Labels"]
                if wanted is None or labels.get("com.docker.compose.project") == wanted:
                    ids.append(container["Id"])
            return 0, "\n".join(ids) + ("\n" if ids else ""), ""
        if head == "compose":
            return 0, "", ""
        return 0, "", ""

    def run_container(self, args):
        if "--rm" in args:
            image = args[args.index("--entrypoint") + 2]
            supported = self.shell.get(image, True)
            if supported:
                return 0, "", ""
            return 127, "", "no such file: sleep"
        name = args[args.index("--name") + 1]
        labels = dict()
        for index, item in enumerate(args):
            if item == "--label":
                key, _, value = args[index + 1].partition("=")
                labels[key] = value
        image = args[args.index("--entrypoint") + 2]
        mounts = []
        if "--mount" in args:
            spec = args[args.index("--mount") + 1]
            fields = dict()
            for part in spec.split(","):
                key, _, value = part.partition("=")
                fields[key] = value
            if fields.get("type") == "volume":
                mounts.append({
                    "Type": "volume",
                    "Name": fields.get("source", ""),
                    "Destination": fields.get("target", ""),
                    "RW": False,
                })
        cid = self.next_id()
        container = {
            "Id": cid,
            "Name": "/" + name,
            "Image": image,
            "Config": {"Image": image, "Labels": labels},
            "State": {"Running": True},
            "HostConfig": {"RestartPolicy": {"Name": "always"}},
            "Mounts": mounts,
        }
        self.containers[cid] = container
        return 0, cid + "\n", ""


def mutating_calls(calls):
    bad = []
    for args in calls:
        if not args:
            continue
        if args[0] in ("run", "rm", "start", "compose"):
            bad.append(args)
        elif args[0] == "volume" and len(args) > 1 and args[1] in ("create", "rm"):
            bad.append(args)
        elif args[0] == "image" and len(args) > 1 and args[1] in ("tag", "pull", "rm"):
            bad.append(args)
    return bad


class ManifestAuthorityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "secrets" / "alpha"
        self.root.mkdir(parents=True)
        self.docker = FakeDocker()
        self.local_auth = self.base / "var-lib-mega2"
        self.local_auth.mkdir()
        self._prev_local_auth = os.environ.get("MEGA2_LOCAL_AUTHORITY_DIR")
        os.environ["MEGA2_LOCAL_AUTHORITY_DIR"] = str(self.local_auth)
        self.addCleanup(self._restore_local_auth)

    def _restore_local_auth(self):
        if self._prev_local_auth is None:
            os.environ.pop("MEGA2_LOCAL_AUTHORITY_DIR", None)
        else:
            os.environ["MEGA2_LOCAL_AUTHORITY_DIR"] = self._prev_local_auth

    def reset_host_authority(self):
        self.docker.volumes.pop("mega2-authority-pin", None)
        record = self.local_auth / ".mega2-authority.json"
        if record.exists():
            record.unlink()

    def anchored(self, project="alpha", deployment_id="dep-1", state="clean", grant=None, pinned=None):
        doc = manifest.new_manifest(deployment_id, project, str(self.root), now="2026-01-01T00:00:00Z")
        doc["challenge_state"] = state
        doc["active_grant"] = grant
        if pinned is not None:
            doc["pinned_images"] = pinned
        written = manifest.sync_manifest_durable(
            manifest.manifest_path(self.root), doc, fsync_parent=lambda path: None
        )
        labels = manifest.expected_labels(project, deployment_id, str(self.root))
        volume_name = "mega2-auth-" + project
        self.docker.volumes[volume_name] = {"Name": volume_name, "Labels": labels}
        self.docker.add_container(
            volume_name,
            labels=labels,
            mounts=[{"Type": "volume", "Name": volume_name, "Destination": "/var/run/mega2-authority-pin", "RW": False}],
        )
        manifest.establish_local_authority_record(
            deployment_id, project, str(self.root), self.docker, fsync_parent=lambda path: None
        )
        return written

    # ---- manifest durability -------------------------------------------

    def test_dl15_sync_manifest_durable_atomic_0600(self):
        path = manifest.manifest_path(self.root)
        doc = manifest.new_manifest("dep-1", "alpha", str(self.root), now="2026-01-01T00:00:00Z")
        seen = []

        def fsync_parent(parent):
            if path.is_file():
                seen.append((str(parent), path.read_text(encoding="utf-8")))

        written = manifest.sync_manifest_durable(path, doc, fsync_parent=fsync_parent, now="2026-01-01T00:00:01Z")
        self.assertEqual(written["schema_version"], 1)
        self.assertEqual(written["authority_tx_id"], 1)
        self.assertEqual(written["updated_at"], "2026-01-01T00:00:01Z")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertTrue(seen, "parent directory must be fsynced after os.replace")
        self.assertIn('"authority_tx_id": 1', seen[0][1])
        self.assertEqual([p.name for p in self.root.iterdir()], ["deployment-manifest.json"])
        again = manifest.sync_manifest_durable(path, written, fsync_parent=fsync_parent)
        self.assertEqual(again["authority_tx_id"], 2)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["authority_tx_id"], 2)

    def test_dl15_dir_sync_failure_blocks_until_resync(self):
        path = manifest.manifest_path(self.root)
        doc = manifest.new_manifest("dep-1", "alpha", str(self.root), now="2026-01-01T00:00:00Z")
        attempts = {"count": 0}

        def failing_fsync(parent):
            if not path.is_file():
                return manifest.fsync_dir(parent)
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise OSError("directory fsync failed")

        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.sync_manifest_durable(path, doc, fsync_parent=failing_fsync)
        self.assertEqual(caught.exception.code, "MANIFEST_DIR_SYNC_PENDING")
        self.assertTrue(manifest.manifest_sync_pending(path))
        loaded = manifest.load_manifest(path)
        self.assertEqual(loaded["authority_tx_id"], 1)
        info = manifest.inspect_local_write_authority(
            loaded, "deploy", read_only=True, docker=self.docker, authority_root=self.root, project="alpha"
        )
        self.assertFalse(info["allowed"])
        self.assertEqual(info["error"]["code"], "MANIFEST_DIR_SYNC_REQUIRED")
        read_only = manifest.inspect_local_write_authority(
            loaded, "status", read_only=True, authority_root=self.root, project="alpha"
        )
        self.assertTrue(read_only["allowed"])
        reconciled = manifest.sync_manifest_durable(path)
        self.assertEqual(reconciled["authority_tx_id"], 1)
        self.assertFalse(manifest.manifest_sync_pending(path))
        labels = manifest.expected_labels("alpha", "dep-1", str(self.root))
        self.docker.volumes["mega2-auth-alpha"] = {"Name": "mega2-auth-alpha", "Labels": labels}
        self.docker.add_container(
            "mega2-auth-alpha",
            labels=labels,
            mounts=[{"Type": "volume", "Name": "mega2-auth-alpha", "Destination": "/var/run/mega2-authority-pin", "RW": False}],
        )
        manifest.establish_local_authority_record(
            "dep-1", "alpha", str(self.root), self.docker, fsync_parent=lambda path: None
        )
        allowed = manifest.inspect_local_write_authority(
            loaded, "deploy", read_only=True, docker=self.docker, authority_root=self.root, project="alpha"
        )
        self.assertTrue(allowed["allowed"])

    def test_dl15_manifest_rejects_plaintext_credentials(self):
        path = manifest.manifest_path(self.root)
        doc = manifest.new_manifest("dep-1", "alpha", str(self.root))
        doc["note"] = "postgresql://app:supersecret@db.invalid:5432/mega2"
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.sync_manifest_durable(path, doc, fsync_parent=lambda parent: None)
        self.assertEqual(caught.exception.code, "MANIFEST_PLAINTEXT_CREDENTIAL")
        self.assertFalse(path.exists())
        second = manifest.new_manifest("dep-1", "alpha", str(self.root))
        second["password"] = "hunter2"
        with self.assertRaises(manifest.AuthorityError) as caught2:
            manifest.validate_manifest(second)
        self.assertEqual(caught2.exception.code, "MANIFEST_PLAINTEXT_CREDENTIAL")
        pgpass = manifest.new_manifest("dep-1", "alpha", str(self.root))
        pgpass["PGPASS"] = "example"
        with self.assertRaises(manifest.AuthorityError) as caught_pg:
            manifest.validate_manifest(pgpass)
        self.assertEqual(caught_pg.exception.code, "MANIFEST_PLAINTEXT_CREDENTIAL")
        nested = manifest.new_manifest("dep-1", "alpha", str(self.root))
        nested["db"] = {"pwd": "example"}
        with self.assertRaises(manifest.AuthorityError) as caught_pwd:
            manifest.sync_manifest_durable(path, nested, fsync_parent=lambda parent: None)
        self.assertEqual(caught_pwd.exception.code, "MANIFEST_PLAINTEXT_CREDENTIAL")
        self.assertFalse(path.exists())
        for note in (
            "redis://:example@cache.invalid:6379/0",
            "postgresql://db.invalid/mega2?password=example",
            "host=db.invalid user=app password=example",
        ):
            blocked = manifest.new_manifest("dep-1", "alpha", str(self.root))
            blocked["note"] = note
            with self.assertRaises(manifest.AuthorityError) as caught_note:
                manifest.sync_manifest_durable(path, blocked, fsync_parent=lambda parent: None)
            self.assertEqual(caught_note.exception.code, "MANIFEST_PLAINTEXT_CREDENTIAL")
            self.assertFalse(path.exists())

    # ---- anchor image resolution ---------------------------------------

    def test_dl15_resolve_anchor_image_order(self):
        docker = FakeDocker()
        docker.add_image("nginx:stable-alpine")
        docker.add_image("redis:8.10.1-alpine3.23")
        docker.add_image("postgres:18.7-alpine3.24")
        docker.add_image("genedna/mega2:latest")
        self.assertEqual(manifest.resolve_anchor_image("alpha", docker), "nginx:stable-alpine")
        docker.shell["nginx:stable-alpine"] = False
        self.assertEqual(manifest.resolve_anchor_image("alpha", docker), "redis:8.10.1-alpine3.23")
        docker.shell["redis:8.10.1-alpine3.23"] = False
        self.assertEqual(manifest.resolve_anchor_image("alpha", docker), "postgres:18.7-alpine3.24")
        docker.shell["postgres:18.7-alpine3.24"] = False
        self.assertEqual(manifest.resolve_anchor_image("alpha", docker), "genedna/mega2:latest")
        docker.add_image("custom/anchor:1")
        self.assertEqual(manifest.resolve_anchor_image("alpha", docker, explicit="custom/anchor:1"), "custom/anchor:1")
        auth_id = docker.add_image("auth-image")
        labels = manifest.expected_labels("alpha", "dep-9", str(self.root))
        docker.add_container("mega2-auth-alpha", image=auth_id, labels=labels)
        self.assertEqual(manifest.resolve_anchor_image("alpha", docker), auth_id)

    def test_dl15_pull_first_deploy_anchor_and_unsupported(self):
        target = "genedna/mega2@sha256:" + hexid("anchor")
        docker = FakeDocker()
        self.assertEqual(
            manifest.resolve_anchor_image("alpha", docker, explicit="genedna/mega2:latest", allow_pull=True),
            target,
        )
        self.assertIn(("image", "pull", target), docker.calls)
        empty = FakeDocker()
        empty.shell[target] = False
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.resolve_anchor_image("alpha", empty, allow_pull=True)
        self.assertEqual(caught.exception.code, "ANCHOR_IMAGE_UNSUPPORTED")
        self.assertIn(("image", "pull", target), empty.calls)
        with self.assertRaises(manifest.AuthorityError) as caught2:
            manifest.resolve_anchor_image("alpha", empty, allow_pull=False)
        self.assertEqual(caught2.exception.code, "ANCHOR_IMAGE_UNSUPPORTED")

    def test_dl87_cold_installer_authority_pulls_only_digest(self):
        env = dict(os.environ, HOME=str(self.base), MEGA2_DEPLOY_PULL_POLICY="never")
        with self.assertRaises(app.schema.ConfigError):
            app._run_with_write_authority("deploy", "alpha", env, lambda: self.fail("offline install"),
                                          docker=self.docker, deploy_dir=self.base)
        self.assertFalse(any(c[:2] in (("manifest", "inspect"), ("image", "pull")) for c in self.docker.calls))
        env["MEGA2_DEPLOY_PULL_POLICY"] = "missing"
        result = app._run_with_write_authority("deploy", "alpha", env, lambda: "installed",
                                                docker=self.docker, deploy_dir=self.base)
        self.assertEqual(result, "installed")
        target = "genedna/mega2@sha256:" + hexid("anchor")
        self.assertEqual([c for c in self.docker.calls if "pull" in c], [("image", "pull", target)])
        self.assertTrue(any(c[0] == "run" and target in c for c in self.docker.calls))

    # ---- lock container ------------------------------------------------

    def owner(self, **overrides):
        owner = {
            "host_id": "host-a",
            "boot_id": "boot-1",
            "pid": 4242,
            "pid_starttime": "777",
            "authority_root": str(self.root),
        }
        owner.update(overrides)
        return owner

    def test_dl15_lock_container_argv_and_verify(self):
        self.docker.add_image("nginx:stable-alpine")
        token = "a" * 64
        handle = manifest.acquire_lock(
            "alpha", self.root, self.docker, "nginx:stable-alpine", self.owner(), token=token
        )
        creates = [call for call in self.docker.calls if call and call[0] == "run"]
        self.assertEqual(len(creates), 1)
        argv = creates[0]
        for flag in ("--restart=always", "--read-only", "--cap-drop", "--memory", "--pids-limit", "--entrypoint"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("--network") + 1], "none")
        self.assertEqual(argv[argv.index("--cap-drop") + 1], "ALL")
        self.assertEqual(argv[argv.index("--security-opt") + 1], "no-new-privileges")
        self.assertEqual(argv[argv.index("--memory") + 1], "16m")
        self.assertEqual(argv[argv.index("--pids-limit") + 1], "8")
        self.assertEqual(argv[argv.index("--name") + 1], "mega2-lock-alpha")
        self.assertEqual(argv[-1], manifest.LOCK_LOOP)
        self.assertNotIn("com.docker.compose.project", " ".join(argv))
        self.assertIn("com.mega2.lock_token=" + token, argv)
        self.assertIn("com.mega2.owner_host_id=host-a", argv)
        self.assertIn("com.mega2.owner_boot_id=boot-1", argv)
        self.assertIn("com.mega2.owner_pid=4242", argv)
        self.assertIn("com.mega2.owner_pid_starttime=777", argv)
        self.assertIn("com.mega2.authority_root=" + str(self.root), argv)
        self.assertEqual(handle.name, "mega2-lock-alpha")
        self.assertRegex(handle.cid, r"^[0-9a-f]{64}$")
        self.assertTrue(manifest.release_lock(handle, self.docker))
        self.assertIn(("rm", "-f", handle.cid), self.docker.calls)

    def test_dl15_stale_lock_refuses_incomplete_or_changed_identity(self):
        for case in ("missing-token", "short-token", "wrong-root", "changed-token", "changed-owner", "revived"):
            with self.subTest(case=case):
                docker = FakeDocker()
                labels = {
                    manifest.LABEL_LOCK_TOKEN: "a" * 64,
                    manifest.LABEL_LOCK_ROOT: str(self.root),
                    manifest.LABEL_OWNER_HOST: "host-a",
                    manifest.LABEL_OWNER_BOOT: "boot-1",
                    manifest.LABEL_OWNER_PID: "555",
                }
                if case == "missing-token":
                    del labels[manifest.LABEL_LOCK_TOKEN]
                elif case == "short-token":
                    labels[manifest.LABEL_LOCK_TOKEN] = "a"
                elif case == "wrong-root":
                    labels[manifest.LABEL_LOCK_ROOT] = str(self.root / "other")
                cid = docker.add_container("mega2-lock-alpha", labels=labels)

                def on_call(args):
                    if args[0] == "inspect" and args[-1] == cid:
                        current = docker.containers[cid]["Config"]["Labels"]
                        if case == "changed-token":
                            current[manifest.LABEL_LOCK_TOKEN] = "b" * 64
                        elif case == "changed-owner":
                            current[manifest.LABEL_OWNER_PID] = "556"

                docker.on_call = on_call
                probes = iter([(False, None), (case == "revived", None)])
                with self.assertRaises(manifest.AuthorityError) as caught:
                    manifest.acquire_lock("alpha", self.root, docker, "nginx:stable-alpine",
                                          self.owner(), probe=lambda pid: next(probes))
                expected = "LOCK_HELD" if case == "revived" else "LOCK_IDENTITY_MISMATCH"
                self.assertEqual(caught.exception.code, expected)
                self.assertFalse(any(call[0] in ("rm", "run") for call in docker.calls))
                self.assertIn(cid, docker.containers)

    def test_dl15_lock_collision_dead_pid_and_live_pid(self):
        labels = {
            "com.mega2.lock_token": "b" * 64,
            "com.mega2.owner_host_id": "host-a",
            "com.mega2.owner_boot_id": "boot-1",
            "com.mega2.owner_pid": "555",
            "com.mega2.owner_pid_starttime": "111",
            "com.mega2.authority_root": str(self.root),
        }
        old_id = self.docker.add_container("mega2-lock-alpha", labels=labels)
        handle = manifest.acquire_lock(
            "alpha",
            self.root,
            self.docker,
            "nginx:stable-alpine",
            self.owner(pid=555, pid_starttime="111"),
            token="c" * 64,
            attempts=1,
            probe=lambda pid: (False, None),
        )
        self.assertIn(("rm", "-f", old_id), self.docker.calls)
        self.assertNotEqual(handle.cid, old_id)
        self.assertNotIn(old_id, self.docker.containers)

        live = FakeDocker()
        live_id = live.add_container("mega2-lock-alpha", labels=labels)
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.acquire_lock(
                "alpha",
                self.root,
                live,
                "nginx:stable-alpine",
                self.owner(pid=555, pid_starttime="111"),
                token="c" * 64,
                attempts=1,
                probe=lambda pid: (True, "111"),
            )
        self.assertEqual(caught.exception.code, "LOCK_HELD")
        self.assertNotIn(("rm", "-f", live_id), live.calls)
        self.assertIn(live_id, live.containers)

        stopped = FakeDocker()
        stopped_id = stopped.add_container("mega2-lock-alpha", labels=labels)
        with self.assertRaises(manifest.AuthorityError) as caught_stop:
            manifest.acquire_lock(
                "alpha",
                self.root,
                stopped,
                "nginx:stable-alpine",
                self.owner(pid=555, pid_starttime="111"),
                token="d" * 64,
                attempts=1,
                probe=lambda pid: (True, "111"),
            )
        self.assertEqual(caught_stop.exception.code, "LOCK_HELD")
        self.assertIn(stopped_id, stopped.containers)

        reused = FakeDocker()
        reused_id = reused.add_container("mega2-lock-alpha", labels=labels)
        manifest.acquire_lock(
            "alpha",
            self.root,
            reused,
            "nginx:stable-alpine",
            self.owner(pid=555, pid_starttime="111"),
            token="e" * 64,
            attempts=1,
            probe=lambda pid: (True, "222"),
        )
        self.assertIn(("rm", "-f", reused_id), reused.calls)

        remote = FakeDocker()
        remote_labels = dict(labels)
        remote_labels["com.mega2.owner_host_id"] = "host-b"
        remote_labels["com.mega2.owner_boot_id"] = "boot-remote"
        remote.add_container("mega2-lock-alpha", labels=remote_labels)
        with self.assertRaises(manifest.AuthorityError) as caught_remote:
            manifest.acquire_lock(
                "alpha",
                self.root,
                remote,
                "nginx:stable-alpine",
                self.owner(pid=555, pid_starttime="111"),
                token="f" * 64,
                attempts=1,
                probe=lambda pid: (False, None),
            )
        self.assertEqual(caught_remote.exception.code, "LOCK_REMOTE")
        self.assertFalse(any(call and call[0] == "rm" for call in remote.calls))

    def test_dl15_process_lost_kernel_evidence(self):
        labels = {
            "com.mega2.owner_boot_id": "boot-1",
            "com.mega2.owner_pid": "99",
            "com.mega2.owner_pid_starttime": "500",
        }
        owner = {"boot_id": "boot-1"}
        self.assertTrue(manifest.process_lost(labels, owner, probe=lambda pid: (False, None)))
        self.assertTrue(manifest.process_lost(labels, owner, probe=lambda pid: (True, "501")))
        self.assertFalse(manifest.process_lost(labels, owner, probe=lambda pid: (True, "500")))
        self.assertFalse(manifest.process_lost(labels, {"boot_id": "boot-2"}, probe=lambda pid: (True, "500")))
        self.assertTrue(
            manifest.process_lost(
                dict(labels, **{"com.mega2.owner_machine_id": "machine-a"}),
                {"boot_id": "boot-2", "machine_id": "machine-a"},
                probe=lambda pid: (True, "500"),
            )
        )

    def test_dl15_lock_identity_mismatch_never_released(self):
        bad = "f" * 64
        self.docker.responses.append(
            (lambda args: args[0] == "inspect" and args[-1] != "mega2-lock-alpha",
             lambda args: (0, json.dumps([{
                 "Id": args[1],
                 "Name": "/mega2-lock-alpha",
                 "Config": {"Labels": {"com.mega2.lock_token": bad}},
                 "State": {"Running": True},
                 "HostConfig": {"RestartPolicy": {"Name": "always"}},
             }]), ""))
        )
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.acquire_lock(
                "alpha", self.root, self.docker, "nginx:stable-alpine", self.owner(), token="a" * 64
            )
        self.assertEqual(caught.exception.code, "LOCK_IDENTITY_MISMATCH")
        self.assertFalse(any(call and call[0] == "rm" for call in self.docker.calls))

        release = FakeDocker()
        labels = dict()
        labels["com.mega2.lock_token"] = "1" * 64
        cid = release.add_container("mega2-lock-alpha", labels=labels)
        handle = manifest.LockHandle("mega2-lock-alpha", cid, "2" * 64, "alpha", str(self.root))
        with self.assertRaises(manifest.AuthorityError) as caught2:
            manifest.release_lock(handle, release)
        self.assertEqual(caught2.exception.code, "LOCK_IDENTITY_MISMATCH")
        self.assertIn(cid, release.containers)
        self.assertFalse(any(call and call[0] == "rm" for call in release.calls))

    def test_dl15_daemon_unreachable_fails_closed(self):
        self.docker.daemon_error = "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?"
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.acquire_lock(
                "alpha", self.root, self.docker, "nginx:stable-alpine", self.owner(), token="a" * 64
            )
        self.assertEqual(caught.exception.code, "DAEMON_UNREACHABLE")
        self.assertEqual(list(self.root.iterdir()), [])
        with self.assertRaises(manifest.AuthorityError) as caught2:
            manifest.resolve_anchor_image("alpha", self.docker)
        self.assertEqual(caught2.exception.code, "DAEMON_UNREACHABLE")

    # ---- read-only inspection and adoption -----------------------------

    def test_dl15_inspect_is_pure_readonly(self):
        before = sorted(p.name for p in self.root.iterdir())
        info = manifest.inspect_local_write_authority(
            None, "deploy", read_only=True, docker=self.docker, authority_root=self.root, project="alpha"
        )
        self.assertEqual(info["state"], "first_claim")
        self.assertTrue(info["allowed"])
        self.assertTrue(info["read_only"])
        self.assertEqual(mutating_calls(self.docker.calls), [])
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), before)
        self.assertFalse(manifest.claim_intent_path(self.root).exists())
        with self.assertRaises(manifest.AuthorityError) as caught_read_only:
            manifest.inspect_local_write_authority(None, "deploy", read_only=False, authority_root=self.root, project="alpha")
        self.assertEqual(caught_read_only.exception.code, "READ_ONLY_REQUIRED")
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.inspect_local_write_authority(None, "warp", read_only=True, authority_root=self.root, project="alpha")
        self.assertEqual(caught.exception.code, "UNKNOWN_OPERATION")

    def test_dl15_authority_conflict_foreign_volume(self):
        volume_name = "mega2-auth-alpha"
        self.docker.volumes[volume_name] = {"Name": volume_name, "Labels": {}}
        info = manifest.inspect_local_write_authority(
            None, "deploy", read_only=True, docker=self.docker, authority_root=self.root, project="alpha"
        )
        self.assertFalse(info["allowed"])
        self.assertEqual(info["error"]["code"], "AUTHORITY_CONFLICT")
        self.assertNotIn(("volume", "rm", volume_name), self.docker.calls)
        self.assertIn(volume_name, self.docker.volumes)
        self.docker.volumes[volume_name] = {
            "Name": volume_name,
            "Labels": manifest.expected_labels("alpha", "other", "/elsewhere"),
        }
        info2 = manifest.inspect_local_write_authority(
            None, "deploy", read_only=True, docker=self.docker, authority_root=self.root, project="alpha"
        )
        self.assertEqual(info2["error"]["code"], "AUTHORITY_CONFLICT")
        self.assertIn(volume_name, self.docker.volumes)

    def test_dl15_commit_adoption_order_and_cleanup(self):
        intent = manifest.claim_intent_path(self.root)
        observed = {"intent_before_first_mutation": None, "manifest_seen_before_container": None}

        def hook(args):
            mutating = (args[0] == "volume" and len(args) > 1 and args[1] == "create") or (
                args[0] == "run" and len(args) > 1 and args[1] == "-d"
            )
            if mutating and observed["intent_before_first_mutation"] is None:
                observed["intent_before_first_mutation"] = intent.exists()
            if args[0] == "run" and args[1] == "-d":
                observed["manifest_seen_before_container"] = manifest.manifest_path(self.root).exists()

        self.docker.on_call = hook
        info = manifest.inspect_local_write_authority(
            None, "deploy", read_only=True, docker=self.docker, authority_root=self.root, project="alpha"
        )
        result = manifest.commit_local_write_authority_adoption(
            info, self.docker, anchor_image="nginx:stable-alpine", now="2026-01-01T00:00:05Z"
        )
        written = result["manifest"]
        self.assertEqual(written["authority_tx_id"], 1)
        self.assertEqual(written["schema_version"], 1)
        self.assertEqual(written["deployment_id"], info["deployment_id"])
        self.assertEqual(stat.S_IMODE(manifest.manifest_path(self.root).stat().st_mode), 0o600)
        self.assertTrue(observed["intent_before_first_mutation"])
        self.assertFalse(observed["manifest_seen_before_container"])
        self.assertFalse(intent.exists())
        calls = self.docker.calls
        volume_at = next(i for i, c in enumerate(calls) if c[0] == "volume" and c[1] == "create")
        run_at = next(i for i, c in enumerate(calls) if c[0] == "run")
        self.assertLess(volume_at, run_at)
        volume = self.docker.volumes["mega2-auth-alpha"]
        labels = manifest.expected_labels("alpha", info["deployment_id"], str(self.root))
        self.assertEqual(volume["Labels"], labels)
        self.assertNotIn("com.docker.compose.project", " ".join(calls[run_at]))
        self.assertIn(
            "--mount",
            calls[run_at],
        )
        self.assertEqual(manifest.load_manifest(manifest.manifest_path(self.root))["deployment_id"], info["deployment_id"])

    def test_dl15_prefix0b_0c_and_prefix1_resume(self):
        # Prefix 0b: labelled volume exists, container missing.
        intent = {
            "phase": "claiming",
            "deployment_id": "dep-0b",
            "authority_root": str(self.root),
            "project": "alpha",
            "created_at": "2026-01-01T00:00:00Z",
        }
        labels = manifest.expected_labels("alpha", "dep-0b", str(self.root))
        self.docker.volumes["mega2-auth-alpha"] = {"Name": "mega2-auth-alpha", "Labels": labels}
        manifest.write_claim_intent(self.root, intent, fsync_parent=lambda path: None)
        info = manifest.inspect_local_write_authority(
            None, "deploy", read_only=True, docker=self.docker, authority_root=self.root, project="alpha"
        )
        self.assertEqual(info["state"], "resume_claim_intent")
        self.assertEqual(info["phase"], "0b")
        result = manifest.commit_local_write_authority_adoption(
            info, self.docker, anchor_image="nginx:stable-alpine", fsync_parent=lambda path: None
        )
        self.assertEqual(result["manifest"]["deployment_id"], "dep-0b")
        volume_creates = [c for c in self.docker.calls if c[:2] == ("volume", "create") and "mega2-auth-alpha" in c]
        self.assertEqual(volume_creates, [])
        self.assertFalse(manifest.claim_intent_path(self.root).exists())
        self.assertIn("mega2-auth-alpha", self.docker.volumes)
        self.assertTrue((self.local_auth / "alpha" / ".mega2-authority.json").is_file())

        # Prefix 0c: labelled volume and stopped container.
        other = self.base / "secrets" / "beta"
        other.mkdir(parents=True)
        beta_labels = manifest.expected_labels("beta", "dep-0c", str(other))
        self.docker.volumes["mega2-auth-beta"] = {"Name": "mega2-auth-beta", "Labels": beta_labels}
        stopped = self.docker.add_container(
            "mega2-auth-beta",
            labels=beta_labels,
            running=False,
            mounts=[{"Type": "volume", "Name": "mega2-auth-beta", "Destination": "/var/run/mega2-authority-pin", "RW": False}],
        )
        manifest.write_claim_intent(
            other,
            {
                "phase": "claiming",
                "deployment_id": "dep-0c",
                "authority_root": str(other),
                "project": "beta",
                "created_at": "2026-01-01T00:00:00Z",
            },
            fsync_parent=lambda path: None,
        )
        info_c = manifest.inspect_local_write_authority(
            None, "deploy", read_only=True, docker=self.docker, authority_root=other, project="beta"
        )
        self.assertEqual(info_c["phase"], "0c")
        result_c = manifest.commit_local_write_authority_adoption(
            info_c, self.docker, anchor_image="nginx:stable-alpine", fsync_parent=lambda path: None
        )
        self.assertEqual(result_c["manifest"]["deployment_id"], "dep-0c")
        self.assertTrue(self.docker.containers[stopped]["State"]["Running"])
        self.assertIn(("start", stopped), self.docker.calls)
        self.assertIn("mega2-auth-beta", self.docker.volumes)
        self.assertTrue((self.local_auth / "alpha" / ".mega2-authority.json").is_file())
        self.assertTrue((self.local_auth / "beta" / ".mega2-authority.json").is_file())

        # Prefix 1: running anchors plus intent, no manifest.
        gamma = self.base / "secrets" / "gamma"
        gamma.mkdir(parents=True)
        gamma_labels = manifest.expected_labels("gamma", "dep-1", str(gamma))
        self.docker.volumes["mega2-auth-gamma"] = {"Name": "mega2-auth-gamma", "Labels": gamma_labels}
        self.docker.add_container(
            "mega2-auth-gamma",
            labels=gamma_labels,
            mounts=[{"Type": "volume", "Name": "mega2-auth-gamma", "Destination": "/var/run/mega2-authority-pin", "RW": False}],
        )
        manifest.write_claim_intent(
            gamma,
            {
                "phase": "claiming",
                "deployment_id": "dep-1",
                "authority_root": str(gamma),
                "project": "gamma",
                "created_at": "2026-01-01T00:00:00Z",
            },
            fsync_parent=lambda path: None,
        )
        info_1 = manifest.inspect_local_write_authority(
            None, "deploy", read_only=True, docker=self.docker, authority_root=gamma, project="gamma"
        )
        self.assertEqual(info_1["phase"], "1")
        result_1 = manifest.commit_local_write_authority_adoption(
            info_1, self.docker, anchor_image="nginx:stable-alpine", fsync_parent=lambda path: None
        )
        self.assertEqual(result_1["manifest"]["deployment_id"], "dep-1")
        self.assertFalse(manifest.claim_intent_path(gamma).exists())

    def test_dl15_prefix_conflict_and_schema0_adoption(self):
        conflicting = manifest.expected_labels("alpha", "foreign", "/other/root")
        self.docker.volumes["mega2-auth-alpha"] = {"Name": "mega2-auth-alpha", "Labels": conflicting}
        manifest.write_claim_intent(
            self.root,
            {
                "phase": "claiming",
                "deployment_id": "dep-1",
                "authority_root": str(self.root),
                "project": "alpha",
                "created_at": "2026-01-01T00:00:00Z",
            },
            fsync_parent=lambda path: None,
        )
        info = manifest.inspect_local_write_authority(
            None, "deploy", read_only=True, docker=self.docker, authority_root=self.root, project="alpha"
        )
        self.assertFalse(info["allowed"])
        self.assertEqual(info["error"]["code"], "AUTHORITY_CONFLICT")

        # schema=0 DL-06 deployment kept after wipe: scope + bind owner marker.
        schema_root = self.base / "secrets" / "delta"
        schema_root.mkdir(parents=True)
        bind_parent = self.base / "data"
        bind_parent.mkdir()
        real = bind_parent / "postgres"
        real.mkdir()
        info_stat = real.stat()
        digest = hashlib.sha256(str(real).encode("utf-8")).hexdigest()[:12]
        marker = bind_parent / ("mega2-owner-placeholder")  # replaced below
        marker = bind_parent / f".mega2-owner-postgres-{digest}.json"
        marker.write_text(
            json.dumps(
                {
                    "project": "delta",
                    "role": "postgres",
                    "realpath": str(real),
                    "st_dev": info_stat.st_dev,
                    "st_ino": info_stat.st_ino,
                    "authority_root": str(schema_root),
                }
            ),
            encoding="utf-8",
        )
        manifest.scope_path(schema_root).write_text(
            json.dumps(
                {
                    "authority_schema": 0,
                    "project": "delta",
                    "authority_root": str(schema_root),
                    "binds": [
                        {
                            "role": "postgres",
                            "realpath": str(real),
                            "st_dev": info_stat.st_dev,
                            "st_ino": info_stat.st_ino,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        clean = FakeDocker()
        clean.add_image("nginx:stable-alpine")
        info_s = manifest.inspect_local_write_authority(
            None, "deploy", read_only=True, docker=clean, authority_root=schema_root, project="delta"
        )
        self.assertEqual(info_s["state"], "adopt_schema0")
        self.assertTrue(info_s["allowed"])
        result = manifest.commit_local_write_authority_adoption(
            info_s,
            clean,
            anchor_image="nginx:stable-alpine",
            fsync_parent=lambda path: None,
        )
        self.assertEqual(result["manifest"]["adoption_source"], "adopt_schema0")
        self.assertTrue(manifest.scope_path(schema_root).exists())
        self.assertTrue(marker.exists())
        marker.unlink()
        denied = manifest.inspect_local_write_authority(
            None, "deploy", read_only=True, docker=FakeDocker(), authority_root=schema_root, project="delta"
        )
        self.assertFalse(denied["allowed"])
        self.assertEqual(denied["error"]["code"], "AUTHORITY_CONFLICT")

    def test_dl15_op_matrix_frozen_states(self):
        cases = [
            ("clean", None, "deploy", True),
            ("cutover_committed", None, "deploy", True),
            ("cutover-frozen", None, "deploy", False),
            ("clean", {"grant_tx_id": 1}, "deploy", False),
            ("cutover-frozen", None, "status", True),
            ("cutover-frozen", None, "wipe", False),
            ("REVOKED", None, "wipe", True),
            ("PENDING", None, "wipe", False),
            ("committing", None, "wipe", False),
            ("migrated-out", {"consumed_revoke_commit": "abc"}, "migrate_unfreeze_revoke", True),
            ("REVOKED", None, "migrate_import_cutover", False),
        ]
        for state, grant, op, expected in cases:
            with self.subTest(state=state, op=op):
                path = manifest.manifest_path(self.root)
                if path.exists():
                    path.unlink()
                doc = manifest.new_manifest("dep-x", "alpha", str(self.root))
                doc["challenge_state"] = state
                doc["active_grant"] = grant
                manifest.sync_manifest_durable(
                    path, doc, fsync_parent=lambda path: None
                )
                labels = manifest.expected_labels("alpha", "dep-x", str(self.root))
                self.docker.volumes["mega2-auth-alpha"] = {"Name": "mega2-auth-alpha", "Labels": labels}
                if self.docker.find_container("mega2-auth-alpha") is None:
                    self.docker.add_container(
                        "mega2-auth-alpha",
                        labels=labels,
                        mounts=[{"Type": "volume", "Name": "mega2-auth-alpha", "Destination": "/var/run/mega2-authority-pin", "RW": False}],
                    )
                manifest.establish_local_authority_record(
                    "dep-x", "alpha", str(self.root), self.docker, fsync_parent=lambda path: None
                )
                info = manifest.inspect_local_write_authority(
                    manifest.load_manifest(manifest.manifest_path(self.root)),
                    op,
                    read_only=True,
                    docker=self.docker,
                    authority_root=self.root,
                    project="alpha",
                    supplied_revoke_commit="abc",
                )
                self.assertEqual(info["allowed"], expected, info)
        self.assertFalse(self.root.joinpath(".claim-intent.json").exists())

    def test_dl15_authority_repair_allowed_when_anchors_damaged(self):
        written = self.anchored()
        for cid in list(self.docker.containers):
            self.docker.containers.pop(cid)
        self.docker.volumes.clear()
        info = manifest.inspect_local_write_authority(
            written, "authority_repair", read_only=True, docker=self.docker, authority_root=self.root, project="alpha"
        )
        self.assertTrue(info["allowed"])
        self.assertEqual(info["state"], "v1_ready")
        blocked = manifest.inspect_local_write_authority(
            written, "deploy", read_only=True, docker=self.docker, authority_root=self.root, project="alpha"
        )
        self.assertFalse(blocked["allowed"])
        self.assertEqual(blocked["error"]["code"], "AUTHORITY_CONFLICT")

    def test_dl15_cli_and_shell_adapters(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(manifest.cli(["version"]), 0)
        self.assertEqual(json.loads(out.getvalue()), {"schema_version": 1})
        out2 = io.StringIO()
        with redirect_stdout(out2):
            self.assertEqual(app.main(["manifest", "version"]), 0)
        self.assertEqual(json.loads(out2.getvalue())["schema_version"], 1)
        sh = CARD / "scripts" / "deploy_local" / "sh_40_ops.sh"
        env = {"MEGA2_DEPLOY_DIR": str(self.base), "PATH": "/usr/bin:/bin"}
        proc = subprocess.run(
            [
                "bash",
                "-c",
                "set -e; source \"$1\"; dl_lock_container_name alpha; dl_auth_container_name alpha; dl_manifest_path alpha; dl_manifest_lock_token",
                "bash",
                str(sh),
            ],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = proc.stdout.strip().splitlines()
        self.assertEqual(lines[0], "mega2-lock-alpha")
        self.assertEqual(lines[1], "mega2-auth-alpha")
        self.assertEqual(lines[2], str(self.root / "deployment-manifest.json"))
        self.assertRegex(lines[3], r"^[0-9a-f]{64}$")
        syntax = subprocess.run(["bash", "-n", str(sh)], capture_output=True, text=True)
        self.assertEqual(syntax.returncode, 0, syntax.stderr)



    def test_dl15_readonly_status_allowed_with_damaged_anchors_and_fences(self):
        written = self.anchored()
        self.docker.containers.clear()
        self.docker.volumes.clear()
        (self.root / "backup-fence-state.json").write_text("{}", encoding="utf-8")
        info = manifest.inspect_local_write_authority(
            written, "status", read_only=True, docker=self.docker, authority_root=self.root, project="alpha"
        )
        self.assertTrue(info["allowed"])
        self.assertEqual(info["state"], "v1_ready")

    def test_dl15_prereplace_write_error_leaves_no_pending_marker(self):
        bad_target = self.root / "not-a-dir"
        bad_target.write_text("file", encoding="utf-8")
        path = bad_target / "deployment-manifest.json"
        doc = manifest.new_manifest("dep-1", "alpha", str(self.root))
        with self.assertRaises(OSError):
            manifest.sync_manifest_durable(path, doc, fsync_parent=lambda p: None)
        self.assertFalse(manifest.pending_sync_path(path).exists())

    def test_dl15_bundled_script_manifest_version(self):
        bundled = CARD / "deploy-local.sh"
        proc = subprocess.run([str(bundled), "manifest", "version"], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout), {"schema_version": 1})

    def test_dl15_typed_inspect_ignores_shared_name_volume(self):
        volume_name = "mega2-auth-alpha"
        labels = manifest.expected_labels("alpha", "dep-0b", str(self.root))
        self.docker.volumes[volume_name] = {"Name": volume_name, "Labels": labels}
        manifest.write_claim_intent(
            self.root,
            {
                "phase": "claiming",
                "deployment_id": "dep-0b",
                "authority_root": str(self.root),
                "project": "alpha",
                "created_at": "2026-01-01T00:00:00Z",
            },
            fsync_parent=lambda path: None,
        )
        self.assertIsNone(manifest.inspect_object(self.docker, volume_name))
        info = manifest.inspect_local_write_authority(
            None, "deploy", read_only=True, docker=self.docker, authority_root=self.root, project="alpha"
        )
        self.assertEqual(info["phase"], "0b")
        self.assertTrue(info["allowed"])
        self.assertIn(("inspect", "--type", "container", volume_name), self.docker.calls)

    def test_dl15_unknown_daemon_errors_fail_closed(self):
        for message in (
            "context deadline exceeded",
            "failed to connect to the docker API at tcp://10.9.9.9:2376; dial tcp 10.9.9.9:2376: i/o timeout",
            "ssh: connect to host 10.9.9.9 port 22: Operation timed out",
            "tls: failed to verify certificate: x509: certificate signed by unknown authority",
        ):
            docker = FakeDocker()
            docker.daemon_error = message
            info = manifest.inspect_local_write_authority(
                None, "deploy", read_only=True, docker=docker, authority_root=self.root, project="alpha"
            )
            self.assertFalse(info["allowed"], message)
            self.assertEqual(info["error"]["code"], "DAEMON_UNREACHABLE", message)
            self.assertEqual(mutating_calls(docker.calls), [])
        missing = manifest.inspect_local_write_authority(
            None, "deploy", read_only=True, authority_root=self.root, project="alpha"
        )
        self.assertFalse(missing["allowed"])
        self.assertEqual(missing["error"]["code"], "DAEMON_UNREACHABLE")

    def test_dl15_schema0_rejects_live_disk_mismatch(self):
        schema_root = self.base / "secrets" / "delta"
        schema_root.mkdir(parents=True)
        bind_parent = self.base / "data-mismatch"
        bind_parent.mkdir()
        real = bind_parent / "postgres"
        real.mkdir()
        info_stat = real.stat()
        digest = hashlib.sha256(str(real).encode("utf-8")).hexdigest()[:12]
        marker = bind_parent / f".mega2-owner-postgres-{digest}.json"
        marker.write_text(
            json.dumps(
                {
                    "project": "delta",
                    "role": "postgres",
                    "realpath": str(real),
                    "dev": info_stat.st_dev,
                    "ino": info_stat.st_ino + 1,
                    "authority_root": str(schema_root),
                }
            ),
            encoding="utf-8",
        )
        manifest.scope_path(schema_root).write_text(
            json.dumps(
                {
                    "authority_schema": 0,
                    "project": "delta",
                    "authority_root": str(schema_root),
                    "binds": [{"role": "postgres", "realpath": str(real), "dev": info_stat.st_dev, "ino": info_stat.st_ino}],
                    "retained_binds": [],
                }
            ),
            encoding="utf-8",
        )
        denied = manifest.inspect_local_write_authority(
            None, "deploy", read_only=True, docker=FakeDocker(), authority_root=schema_root, project="delta"
        )
        self.assertFalse(denied["allowed"])
        self.assertEqual(denied["error"]["code"], "AUTHORITY_CONFLICT")

    def test_dl15_denied_inspection_cannot_commit_or_resume_aborted_intent(self):
        written = self.anchored(state="cutover-frozen")
        info = manifest.inspect_local_write_authority(
            written, "deploy", read_only=True, docker=self.docker, authority_root=self.root, project="alpha"
        )
        self.assertFalse(info["allowed"])
        before = list(self.docker.calls)
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.commit_local_write_authority_adoption(info, self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(caught.exception.code, "AUTHORITY_STATE_BLOCKED")
        self.assertEqual(mutating_calls(self.docker.calls[len(before):]), [])
        other = self.base / "secrets" / "abort"
        other.mkdir(parents=True)
        manifest.write_claim_intent(
            other,
            {
                "phase": "aborted",
                "deployment_id": "dep-abort",
                "authority_root": str(other),
                "project": "abort",
                "created_at": "2026-01-01T00:00:00Z",
            },
            fsync_parent=lambda path: None,
        )
        aborted = manifest.inspect_local_write_authority(
            None, "deploy", read_only=True, docker=FakeDocker(), authority_root=other, project="abort"
        )
        self.assertFalse(aborted["allowed"])
        self.assertEqual(aborted["error"]["code"], "AUTHORITY_CONFLICT")

    def test_dl15_sigkill_before_replace_reconciles_first_claim(self):
        manifest.write_claim_intent(
            self.root,
            {
                "phase": "claiming",
                "deployment_id": "dep-kill",
                "authority_root": str(self.root),
                "project": "alpha",
                "created_at": "2026-01-01T00:00:00Z",
            },
            fsync_parent=lambda path: None,
        )
        labels = manifest.expected_labels("alpha", "dep-kill", str(self.root))
        self.docker.volumes["mega2-auth-alpha"] = {"Name": "mega2-auth-alpha", "Labels": labels}
        self.docker.add_container(
            "mega2-auth-alpha",
            labels=labels,
            mounts=[{"Type": "volume", "Name": "mega2-auth-alpha", "Destination": "/var/run/mega2-authority-pin", "RW": False}],
        )
        child = r"""
import os, sys
sys.path.insert(0, sys.argv[1])
from deploy_local.py import manifest
path = sys.argv[2]
real_replace = os.replace
def boom(src, dst):
    os.kill(os.getpid(), 9)
    return real_replace(src, dst)
os.replace = boom
doc = manifest.new_manifest("dep-kill", "alpha", sys.argv[3])
manifest.sync_manifest_durable(path, doc)
"""
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-c", child, str(CARD / "scripts"), str(manifest.manifest_path(self.root)), str(self.root)],
            capture_output=True,
            text=True,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        )
        self.assertEqual(proc.returncode, -signal.SIGKILL)
        self.assertTrue(manifest.manifest_sync_pending(manifest.manifest_path(self.root)))
        self.assertFalse(manifest.manifest_path(self.root).exists())
        blocked = manifest.inspect_local_write_authority(
            None, "deploy", read_only=True, docker=self.docker, authority_root=self.root, project="alpha"
        )
        self.assertEqual(blocked["error"]["code"], "MANIFEST_DIR_SYNC_REQUIRED")
        reconciled = manifest.sync_manifest_durable(manifest.manifest_path(self.root))
        self.assertIsNone(reconciled)
        self.assertFalse(manifest.manifest_sync_pending(manifest.manifest_path(self.root)))
        leftovers = [p.name for p in self.root.iterdir() if ".tmp-" in p.name]
        self.assertEqual(leftovers, [])
        resumed = manifest.inspect_local_write_authority(
            None, "deploy", read_only=True, docker=self.docker, authority_root=self.root, project="alpha"
        )
        self.assertTrue(resumed["allowed"])
        self.assertEqual(resumed["phase"], "1")
        self.assertEqual(resumed["deployment_id"], "dep-kill")

    def test_dl15_stale_tx_is_rejected_under_durable_id(self):
        path = manifest.manifest_path(self.root)
        doc = manifest.new_manifest("dep-1", "alpha", str(self.root))
        first = manifest.sync_manifest_durable(path, doc, fsync_parent=lambda parent: None)
        self.assertEqual(first["authority_tx_id"], 1)
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.sync_manifest_durable(path, doc, fsync_parent=lambda parent: None)
        self.assertEqual(caught.exception.code, "MANIFEST_STALE")
        self.assertEqual(manifest.load_manifest(path)["authority_tx_id"], 1)

    def test_dl15_unknown_ps_evidence_never_steals_live_lock(self):
        labels = {
            "com.mega2.lock_token": "b" * 64,
            "com.mega2.owner_host_id": "host-a",
            "com.mega2.owner_boot_id": "boot-1",
            "com.mega2.owner_pid": "555",
            "com.mega2.owner_pid_starttime": "111",
            "com.mega2.authority_root": str(self.root),
        }
        live_id = self.docker.add_container("mega2-lock-alpha", labels=labels)
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.acquire_lock(
                "alpha",
                self.root,
                self.docker,
                "nginx:stable-alpine",
                self.owner(pid=555, pid_starttime="111"),
                token="c" * 64,
                attempts=1,
                probe=lambda pid: (True, None),
            )
        self.assertEqual(caught.exception.code, "LOCK_HELD")
        self.assertIn(live_id, self.docker.containers)
        self.assertFalse(manifest.process_lost(labels, {"boot_id": "boot-1"}, probe=lambda pid: (True, None)))
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"])
        try:
            exists, starttime = manifest.process_state(sleeper.pid)
            self.assertTrue(exists)
            self.assertTrue(starttime)
        finally:
            sleeper.terminate()
            sleeper.wait(timeout=5)

    def test_dl15_matching_boot_id_is_local(self):
        labels = {
            "com.mega2.lock_token": "b" * 64,
            "com.mega2.owner_host_id": "old-hostname",
            "com.mega2.owner_boot_id": "boot-1",
            "com.mega2.owner_pid": "555",
            "com.mega2.owner_pid_starttime": "111",
            "com.mega2.authority_root": str(self.root),
        }
        live_id = self.docker.add_container("mega2-lock-alpha", labels=labels)
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.acquire_lock(
                "alpha",
                self.root,
                self.docker,
                "nginx:stable-alpine",
                self.owner(host_id="new-hostname", boot_id="boot-1", pid=555, pid_starttime="111"),
                token="c" * 64,
                attempts=1,
                probe=lambda pid: (True, "111"),
            )
        self.assertEqual(caught.exception.code, "LOCK_HELD")
        self.assertIn(live_id, self.docker.containers)

    def test_dl15_anchor_verification_requires_policy_mount_and_id(self):
        written = self.anchored()
        container = self.docker.find_container("mega2-auth-alpha")
        container["HostConfig"]["RestartPolicy"]["Name"] = "no"
        info = manifest.inspect_local_write_authority(
            written, "deploy", read_only=True, docker=self.docker, authority_root=self.root, project="alpha"
        )
        self.assertFalse(info["allowed"])
        container["HostConfig"]["RestartPolicy"]["Name"] = "always"
        container["Mounts"][0]["Destination"] = "/other"
        info2 = manifest.inspect_local_write_authority(
            written, "deploy", read_only=True, docker=self.docker, authority_root=self.root, project="alpha"
        )
        self.assertFalse(info2["allowed"])
        self.docker.shell[container["Image"]] = False
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.resolve_anchor_image("alpha", self.docker, allow_pull=False)
        self.assertEqual(caught.exception.code, "ANCHOR_IMAGE_UNSUPPORTED")

    def test_dl15_adoption_writes_local_authority_record_and_pin(self):
        info = manifest.inspect_local_write_authority(
            None, "deploy", read_only=True, docker=self.docker, authority_root=self.root, project="alpha"
        )
        result = manifest.commit_local_write_authority_adoption(
            info, self.docker, anchor_image="nginx:stable-alpine", fsync_parent=lambda path: None
        )
        record = self.local_auth / "alpha" / ".mega2-authority.json"
        self.assertTrue(record.is_file())
        self.assertEqual(stat.S_IMODE(record.stat().st_mode), 0o600)
        data = json.loads(record.read_text(encoding="utf-8"))
        self.assertEqual(data["deployment_id"], result["manifest"]["deployment_id"])
        self.assertEqual(data["pin_volume"], "mega2-auth-alpha")
        self.assertEqual(data["compose_reference"], "mega2-auth-alpha:/var/run/mega2-authority-pin:ro")
        self.assertEqual(manifest.compose_authority_reference("alpha"), data["compose_reference"])
        self.assertIn("mega2-auth-alpha", self.docker.volumes)
        self.assertNotIn("mega2-authority-pin", self.docker.volumes)

    def test_dl15_deferred_commands_stay_unknown_subcommand(self):
        # image-check stays unregistered on both DL-15 and DL-58. status/authority
        # may be unknown here and registered later; this file stays byte-identical.
        err = io.StringIO()
        rc = app.cli_main(["image-check"], stderr=err, stdout=io.StringIO())
        self.assertEqual(rc, 2)
        payload = json.loads(err.getvalue())
        self.assertEqual(payload["error"]["code"], "UNKNOWN_SUBCOMMAND")
        self.assertNotIn("invalid choice", err.getvalue())
        for command in (["status"], ["authority", "unlock"]):
            later = io.StringIO()
            later_rc = app.cli_main(command, stderr=later, stdout=io.StringIO())
            self.assertIn(later_rc, (0, 2, 3))
            self.assertNotIn("invalid choice", later.getvalue())

    def test_dl15_denied_wipe_entry_records_zero_mutations(self):
        written = self.anchored(state="PENDING")
        self.assertEqual(written["challenge_state"], "PENDING")
        calls = []

        def runner(command, **kwargs):
            calls.append(command)
            raise AssertionError("wipe runner must not run")

        err = io.StringIO()
        env = {
            "HOME": str(self.base),
            "MEGA2_DEPLOY_DIR": str(self.base),
            "MEGA2_LOCAL_AUTHORITY_DIR": str(self.local_auth),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        }
        previous = manifest.DockerClient
        manifest.DockerClient = lambda: self.docker
        self.addCleanup(lambda: setattr(manifest, "DockerClient", previous))
        rc = app.cli_main(
            ["wipe", "--confirm-wipe", "--yes", "--non-interactive", "--set", "deployment.project_name=alpha"],
            environ=env,
            stderr=err,
            stdout=io.StringIO(),
            wipe_runner=runner,
        )
        self.assertNotEqual(rc, 0)
        self.assertEqual(calls, [])
        self.assertIn("AUTHORITY_STATE_BLOCKED", err.getvalue())

    def test_dl15_manifest_reconcile_cli(self):
        path = manifest.manifest_path(self.root)
        doc = manifest.new_manifest("dep-1", "alpha", str(self.root))
        manifest.sync_manifest_durable(path, doc, fsync_parent=lambda parent: None)
        out = io.StringIO()
        with redirect_stdout(out):
            rc = manifest.cli(["reconcile", "--authority-root", str(self.root), "--project", "alpha"])
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(out.getvalue())["reconciled"])

    def test_dl15_session_environ_and_resolved_deploy_dir(self):
        self.docker.add_image("nginx:stable-alpine")
        deploy_b = self.base / "deploy-b"
        root_b = deploy_b / "secrets" / "alpha"
        root_b.mkdir(parents=True)
        (root_b / "postgres.env").write_text("POSTGRES_PASSWORD=x\n", encoding="utf-8")
        local_dir = self.base / "injected-local"
        env = {
            "HOME": str(self.base),
            "MEGA2_DEPLOY_DIR": str(self.base / "deploy-a"),
            "MEGA2_LOCAL_AUTHORITY_DIR": str(local_dir),
        }
        previous = os.environ.pop("MEGA2_LOCAL_AUTHORITY_DIR", None)
        self.addCleanup(lambda: os.environ.__setitem__("MEGA2_LOCAL_AUTHORITY_DIR", previous) if previous is not None else None)
        with manifest.WriteAuthoritySession(
            "wipe",
            "alpha",
            docker=self.docker,
            environ=env,
            deploy_dir=str(deploy_b),
            anchor_image="nginx:stable-alpine",
        ) as session:
            self.assertEqual(session.root, root_b.resolve())
            self.assertTrue(manifest.manifest_path(root_b).is_file())
            self.assertTrue((local_dir / "alpha" / ".mega2-authority.json").is_file())
        self.assertFalse((self.base / "deploy-a" / "secrets" / "alpha" / "deployment-manifest.json").exists())
        self.assertIsNone(self.docker.find_container("mega2-lock-alpha"))

    def test_dl15_nonroot_local_authority_fallback(self):
        self.docker.add_image("nginx:stable-alpine")
        env = {"HOME": str(self.base), "MEGA2_DEPLOY_DIR": str(self.base)}
        chosen = manifest.local_authority_dir(env, deploy_dir=str(self.base), authority_root=self.root)
        self.assertNotEqual(str(chosen), "/var/lib/mega2")
        self.assertTrue(str(chosen).startswith(str(self.base)))
        with manifest.WriteAuthoritySession(
            "deploy",
            "alpha",
            docker=self.docker,
            environ=env,
            deploy_dir=str(self.base),
            authority_root=self.root,
            anchor_image="nginx:stable-alpine",
        ):
            record = chosen / "alpha" / ".mega2-authority.json"
            self.assertTrue(record.is_file())
            self.assertEqual(stat.S_IMODE(chosen.stat().st_mode), 0o700)

    def test_dl15_two_projects_share_one_daemon_without_reset(self):
        self.docker.add_image("nginx:stable-alpine")
        beta = self.base / "secrets" / "beta"
        beta.mkdir(parents=True)
        env = {
            "HOME": str(self.base),
            "MEGA2_DEPLOY_DIR": str(self.base),
            "MEGA2_LOCAL_AUTHORITY_DIR": str(self.local_auth),
        }
        with manifest.WriteAuthoritySession(
            "deploy", "alpha", docker=self.docker, environ=env, authority_root=self.root, anchor_image="nginx:stable-alpine"
        ):
            alpha_id = manifest.load_manifest(manifest.manifest_path(self.root))["deployment_id"]
        with manifest.WriteAuthoritySession(
            "deploy", "beta", docker=self.docker, environ=env, authority_root=beta, anchor_image="nginx:stable-alpine"
        ):
            beta_id = manifest.load_manifest(manifest.manifest_path(beta))["deployment_id"]
        self.assertNotEqual(alpha_id, beta_id)
        self.assertIn("mega2-auth-alpha", self.docker.volumes)
        self.assertIn("mega2-auth-beta", self.docker.volumes)
        self.assertTrue((self.local_auth / "alpha" / ".mega2-authority.json").is_file())
        self.assertTrue((self.local_auth / "beta" / ".mega2-authority.json").is_file())
        self.assertEqual(
            manifest.compose_authority_reference("beta"),
            "mega2-auth-beta:/var/run/mega2-authority-pin:ro",
        )

    def test_dl15_positive_session_entry_kills_write_mutants(self):
        self.docker.add_image("nginx:stable-alpine")
        env = {
            "HOME": str(self.base),
            "MEGA2_DEPLOY_DIR": str(self.base),
            "MEGA2_LOCAL_AUTHORITY_DIR": str(self.local_auth),
        }
        marker = manifest.pending_sync_path(manifest.manifest_path(self.root))
        marker.write_text("{}", encoding="utf-8")
        with manifest.WriteAuthoritySession(
            "deploy",
            "alpha",
            docker=self.docker,
            environ=env,
            authority_root=self.root,
            deploy_images={"nginx": "nginx:stable-alpine", "mega2": "example.invalid/mega2:custom"},
        ) as session:
            self.assertIsNotNone(self.docker.find_container("mega2-lock-alpha"))
            self.assertIsNotNone(session.handle)
            held = os.open(str(self.root / ".lock"), os.O_RDWR)
            try:
                import fcntl
                blocked = False
                try:
                    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    blocked = True
                self.assertTrue(blocked)
            finally:
                os.close(held)
            self.assertTrue(manifest.manifest_path(self.root).is_file())
            self.assertFalse(marker.exists())
            self.assertFalse(manifest.claim_intent_path(self.root).exists())
        self.assertIsNone(self.docker.find_container("mega2-lock-alpha"))
        pulls = [call for call in self.docker.calls if call[:2] == ("image", "pull")]
        self.assertNotIn(("image", "pull", "genedna/mega2:latest"), pulls)

    def test_dl15_denied_session_unwinds_and_reacquires(self):
        written = self.anchored(state="PENDING")
        self.assertEqual(written["challenge_state"], "PENDING")
        env = {
            "HOME": str(self.base),
            "MEGA2_DEPLOY_DIR": str(self.base),
            "MEGA2_LOCAL_AUTHORITY_DIR": str(self.local_auth),
        }
        with self.assertRaises(manifest.AuthorityError) as caught:
            with manifest.WriteAuthoritySession(
                "wipe", "alpha", docker=self.docker, environ=env, authority_root=self.root, anchor_image="nginx:stable-alpine"
            ):
                raise AssertionError("denied session must not enter")
        self.assertEqual(caught.exception.code, "AUTHORITY_STATE_BLOCKED")
        self.assertIsNone(self.docker.find_container("mega2-lock-alpha"))
        probe = os.open(str(self.root / ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            import fcntl
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(probe, fcntl.LOCK_UN)
        finally:
            os.close(probe)
        written["challenge_state"] = "clean"
        manifest.sync_manifest_durable(manifest.manifest_path(self.root), written, fsync_parent=lambda path: None)
        with manifest.WriteAuthoritySession(
            "wipe", "alpha", docker=self.docker, environ=env, authority_root=self.root, anchor_image="nginx:stable-alpine"
        ):
            self.assertIsNotNone(self.docker.find_container("mega2-lock-alpha"))
        self.assertIsNone(self.docker.find_container("mega2-lock-alpha"))

    def test_dl15_authority_root_mode_is_0700(self):
        self.docker.add_image("nginx:stable-alpine")
        fresh = self.base / "secrets" / "modeproj"
        env = {"HOME": str(self.base), "MEGA2_LOCAL_AUTHORITY_DIR": str(self.local_auth)}
        with manifest.WriteAuthoritySession(
            "deploy", "modeproj", docker=self.docker, environ=env, authority_root=fresh, anchor_image="nginx:stable-alpine"
        ):
            self.assertEqual(stat.S_IMODE(fresh.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(fresh.stat().st_mode), 0o700)

    def test_dl15_prefix0c_refuses_before_start(self):
        labels = manifest.expected_labels("alpha", "dep-0c", str(self.root))
        self.docker.volumes["mega2-auth-alpha"] = {"Name": "mega2-auth-alpha", "Labels": labels}
        stopped = self.docker.add_container(
            "mega2-auth-alpha",
            labels=labels,
            running=False,
            mounts=[{"Type": "volume", "Name": "mega2-auth-alpha", "Destination": "/other", "RW": False}],
        )
        self.docker.containers[stopped]["HostConfig"]["RestartPolicy"]["Name"] = "no"
        manifest.write_claim_intent(
            self.root,
            {
                "phase": "claiming",
                "deployment_id": "dep-0c",
                "authority_root": str(self.root),
                "project": "alpha",
                "created_at": "2026-01-01T00:00:00Z",
            },
            fsync_parent=lambda path: None,
        )
        info = manifest.inspect_local_write_authority(
            None, "deploy", read_only=True, docker=self.docker, authority_root=self.root, project="alpha"
        )
        self.assertEqual(info["phase"], "0c")
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.commit_local_write_authority_adoption(
                info, self.docker, anchor_image="nginx:stable-alpine", fsync_parent=lambda path: None
            )
        self.assertEqual(caught.exception.code, "AUTHORITY_CONFLICT")
        self.assertFalse(any(call and call[0] == "start" for call in self.docker.calls))
        self.assertFalse(any(call and call[0] == "rm" for call in self.docker.calls))
        self.assertFalse(self.docker.containers[stopped]["State"]["Running"])

    def test_dl15_empty_inspect_payload_fails_closed(self):
        self.docker.responses.append((lambda args: args[:1] == ("inspect",), (0, "[]", "")))
        info = manifest.inspect_local_write_authority(
            None, "deploy", read_only=True, docker=self.docker, authority_root=self.root, project="alpha"
        )
        self.assertFalse(info["allowed"])
        self.assertEqual(info["error"]["code"], "DOCKER_OUTPUT_INVALID")
        self.docker.responses = [(lambda args: args[:2] == ("volume", "inspect"), (0, "null", ""))]
        info2 = manifest.inspect_local_write_authority(
            None, "deploy", read_only=True, docker=self.docker, authority_root=self.root, project="alpha"
        )
        self.assertFalse(info2["allowed"])
        self.assertIn(info2["error"]["code"], ("DOCKER_OUTPUT_INVALID", "DAEMON_UNREACHABLE"))

    def test_dl15_sleep_probe_exit_one_tries_next_image(self):
        docker = FakeDocker()
        docker.add_image("nginx:stable-alpine")
        docker.add_image("redis:8.10.1-alpine3.23")

        def run_probe(*args):
            args = tuple(str(a) for a in args)
            docker.calls.append(args)
            if args and args[0] == "run" and "--rm" in args:
                image = args[args.index("--entrypoint") + 2]
                if image == "nginx:stable-alpine":
                    return 1, "", ""
                return 0, "", ""
            return FakeDocker.run(docker, *args)

        docker.run = run_probe
        self.assertEqual(manifest.resolve_anchor_image("alpha", docker, allow_pull=False), "redis:8.10.1-alpine3.23")
        unsupported = FakeDocker()
        unsupported.add_image("nginx:stable-alpine")
        unsupported.shell["nginx:stable-alpine"] = False
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.resolve_anchor_image(
                "alpha",
                unsupported,
                deploy_images={"nginx": "nginx:stable-alpine"},
                allow_pull=False,
            )
        self.assertEqual(caught.exception.code, "ANCHOR_IMAGE_UNSUPPORTED")

    def test_dl15_v1_ready_requires_local_authority_record(self):
        written = self.anchored()
        record = self.local_auth / "alpha" / ".mega2-authority.json"
        record.unlink()
        info = manifest.inspect_local_write_authority(
            written,
            "deploy",
            read_only=True,
            docker=self.docker,
            authority_root=self.root,
            project="alpha",
            environ={"MEGA2_LOCAL_AUTHORITY_DIR": str(self.local_auth)},
        )
        self.assertFalse(info["allowed"])
        self.assertEqual(info["error"]["code"], "AUTHORITY_CONFLICT")

    def test_dl15_reconcile_waits_for_project_flock(self):
        path = manifest.manifest_path(self.root)
        doc = manifest.new_manifest("dep-1", "alpha", str(self.root))
        manifest.sync_manifest_durable(path, doc, fsync_parent=lambda parent: None)
        marker = manifest.pending_sync_path(path)
        marker.write_text("{}", encoding="utf-8")
        lock_fd = os.open(str(self.root / ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
        import fcntl
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        finished = []

        def reconcile():
            out = io.StringIO()
            with redirect_stdout(out):
                rc = manifest.cli(["reconcile", "--authority-root", str(self.root), "--project", "alpha"])
            finished.append(rc)

        worker = threading.Thread(target=reconcile)
        worker.start()
        time.sleep(0.2)
        self.assertEqual(finished, [])
        self.assertTrue(marker.exists())
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)
        worker.join(5)
        self.assertEqual(finished, [0])
        self.assertFalse(marker.exists())

    def test_dl15_lock_loss_before_publish_keeps_intent(self):
        self.docker.add_image("nginx:stable-alpine")
        info = manifest.inspect_local_write_authority(
            None, "deploy", read_only=True, docker=self.docker, authority_root=self.root, project="alpha"
        )

        def guard():
            raise manifest.AuthorityError("LOCK_IDENTITY_MISMATCH", "lock disappeared before publication")

        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.commit_local_write_authority_adoption(
                info,
                self.docker,
                anchor_image="nginx:stable-alpine",
                fsync_parent=lambda path: None,
                ownership_guard=guard,
            )
        self.assertEqual(caught.exception.code, "LOCK_IDENTITY_MISMATCH")
        self.assertTrue(manifest.claim_intent_path(self.root).exists())
        self.assertFalse(manifest.manifest_path(self.root).exists())

    def test_dl15_schema0_resume_revalidates_binds(self):
        schema_root = self.base / "secrets" / "resume0"
        schema_root.mkdir(parents=True)
        bind_parent = self.base / "data-resume"
        bind_parent.mkdir()
        real = bind_parent / "postgres"
        real.mkdir()
        info_stat = real.stat()
        digest = hashlib.sha256(str(real).encode("utf-8")).hexdigest()[:12]
        marker = bind_parent / f".mega2-owner-postgres-{digest}.json"
        marker.write_text(
            json.dumps(
                {
                    "project": "resume0",
                    "role": "postgres",
                    "realpath": str(real),
                    "dev": info_stat.st_dev,
                    "ino": info_stat.st_ino + 9,
                    "authority_root": str(schema_root),
                }
            ),
            encoding="utf-8",
        )
        manifest.scope_path(schema_root).write_text(
            json.dumps(
                {
                    "authority_schema": 0,
                    "project": "resume0",
                    "authority_root": str(schema_root),
                    "binds": [{"role": "postgres", "realpath": str(real), "dev": info_stat.st_dev, "ino": info_stat.st_ino}],
                    "retained_binds": [],
                }
            ),
            encoding="utf-8",
        )
        manifest.write_claim_intent(
            schema_root,
            {
                "phase": "claiming",
                "deployment_id": "dep-resume",
                "authority_root": str(schema_root),
                "project": "resume0",
                "created_at": "2026-01-01T00:00:00Z",
            },
            fsync_parent=lambda path: None,
        )
        denied = manifest.inspect_local_write_authority(
            None, "deploy", read_only=True, docker=FakeDocker(), authority_root=schema_root, project="resume0"
        )
        self.assertFalse(denied["allowed"])
        self.assertEqual(denied["error"]["code"], "AUTHORITY_CONFLICT")

    def test_dl15_legacy_blank_absence_is_first_claim(self):
        (self.root / "deploy-state.json").write_text("{}", encoding="utf-8")
        denied = manifest.inspect_local_write_authority(
            None, "deploy", read_only=True, docker=self.docker, authority_root=self.root, project="alpha"
        )
        self.assertFalse(denied["allowed"])
        self.assertEqual(denied["error"]["code"], "AUTHORITY_CONFLICT")
        (self.root / "deploy-state.json").unlink()
        self.docker.add_container(
            "legacy-alpha",
            running=False,
            labels={"com.docker.compose.project": "alpha", "com.mega2.authority_root": "/other"},
        )
        foreign = manifest.inspect_local_write_authority(
            None, "wipe", read_only=True, docker=self.docker, authority_root=self.root, project="alpha"
        )
        self.assertFalse(foreign["allowed"])
        self.assertEqual(foreign["error"]["code"], "AUTHORITY_CONFLICT")
        self.assertEqual(mutating_calls(self.docker.calls), [])
        self.docker.containers.clear()
        self.docker.add_container(
            "label-only",
            running=False,
            labels={"com.docker.compose.project": "alpha"},
        )
        label_only = manifest.inspect_local_write_authority(
            None, "wipe", read_only=True, docker=self.docker, authority_root=self.root, project="alpha"
        )
        self.assertFalse(label_only["allowed"])
        self.assertNotEqual(label_only.get("state"), "adopt_legacy")
        self.docker.containers.clear()
        (self.root / "deploy-local.compose.yml").write_text("name: alpha\nservices: {}\n", encoding="utf-8")
        self.docker.volumes["alpha_pg"] = {
            "Name": "alpha_pg",
            "Labels": {"com.docker.compose.project": "alpha"},
        }
        adopted = manifest.inspect_local_write_authority(
            None, "deploy", read_only=True, docker=self.docker, authority_root=self.root, project="alpha"
        )
        self.assertTrue(adopted["allowed"])
        self.assertEqual(adopted["state"], "adopt_legacy")

    def test_dl15_wipe_uses_resolved_deploy_dir_not_env(self):
        deploy_b = self.base / "resolved-b"
        root_b = deploy_b / "secrets" / "alpha"
        root_b.mkdir(parents=True)
        self.root = root_b
        written = self.anchored(state="PENDING")
        self.assertEqual(written["authority_root"], str(root_b))
        calls = []

        def runner(command, **kwargs):
            calls.append(command)
            raise AssertionError("wipe runner must not run")

        err = io.StringIO()
        env = {
            "HOME": str(self.base),
            "MEGA2_DEPLOY_DIR": str(self.base),
            "MEGA2_LOCAL_AUTHORITY_DIR": str(self.local_auth),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        }
        previous = manifest.DockerClient
        manifest.DockerClient = lambda: self.docker
        self.addCleanup(lambda: setattr(manifest, "DockerClient", previous))
        rc = app.cli_main(
            [
                "wipe",
                "--confirm-wipe",
                "--yes",
                "--non-interactive",
                "--set",
                "deployment.project_name=alpha",
                "--set",
                f"deployment.deploy_dir={deploy_b}",
            ],
            environ=env,
            stderr=err,
            stdout=io.StringIO(),
            wipe_runner=runner,
        )
        self.assertNotEqual(rc, 0)
        self.assertEqual(calls, [])
        self.assertIn("AUTHORITY_STATE_BLOCKED", err.getvalue())
        self.assertFalse((self.base / "secrets" / "alpha" / "deployment-manifest.json").exists() and self.base != deploy_b)

    def test_dl15_regenerate_and_external_install_are_wrapped(self):
        from deploy_local.py import secrets_mgr

        self.docker.add_image("nginx:stable-alpine")
        previous = manifest.DockerClient
        manifest.DockerClient = lambda *args, **kwargs: self.docker
        self.addCleanup(lambda: setattr(manifest, "DockerClient", previous))
        held = {"regen": False, "external": False, "unset": [], "probe": 0}
        original_regen = secrets_mgr.regenerate_from_state
        original_install = secrets_mgr.install_external_from_state
        original_probe = app._run_secrets_dry_run_probe

        def regen(state, dry_run=False, **kwargs):
            if not dry_run:
                held["regen"] = self.docker.find_container("mega2-lock-alpha") is not None
                held["regen_project"] = state["values"]["deployment.project_name"]
            return 0

        def install(state, **kwargs):
            project = state["values"]["deployment.project_name"]
            held["external"] = self.docker.find_container(f"mega2-lock-{project}") is not None
            held["unset"] = list(kwargs.get("unset_keys") or [])
            held["probe_before_install"] = held["probe"]
            held["auth_before_install"] = self.docker.find_container(f"mega2-auth-{project}") is not None
            return 0

        def probe(state):
            held["probe"] += 1
            project = state["values"]["deployment.project_name"]
            held["auth_during_probe"] = self.docker.find_container(f"mega2-auth-{project}") is not None

        secrets_mgr.regenerate_from_state = regen
        secrets_mgr.install_external_from_state = install
        app._run_secrets_dry_run_probe = probe
        self.addCleanup(lambda: setattr(secrets_mgr, "regenerate_from_state", original_regen))
        self.addCleanup(lambda: setattr(secrets_mgr, "install_external_from_state", original_install))
        self.addCleanup(lambda: setattr(app, "_run_secrets_dry_run_probe", original_probe))
        deploy = self.base / "wrap-deploy"
        root = deploy / "secrets" / "alpha"
        root.mkdir(parents=True)
        admin = self.base / "admin.dsn"
        mega2 = self.base / "mega2.dsn"
        admin.write_text("postgres://control:secret@db/postgres\n", encoding="utf-8")
        mega2.write_text("postgres://app:secret@db/mega2\n", encoding="utf-8")
        admin.chmod(0o600)
        mega2.chmod(0o600)
        saved = {
            key: os.environ.get(key)
            for key in ("HOME", "MEGA2_DEPLOY_DIR", "MEGA2_LOCAL_AUTHORITY_DIR", "PATH")
        }

        def restore_env():
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

        self.addCleanup(restore_env)
        os.environ["HOME"] = str(self.base)
        os.environ["MEGA2_DEPLOY_DIR"] = str(deploy)
        os.environ["MEGA2_LOCAL_AUTHORITY_DIR"] = str(self.local_auth)
        os.environ["PATH"] = os.environ.get("PATH", "/usr/bin:/bin")
        err = io.StringIO()
        with redirect_stderr(err):
            rc = app.main([
                "cli",
                "--non-interactive",
                "--regenerate-secrets",
                "--set",
                "deployment.project_name=alpha",
                "--set",
                f"deployment.deploy_dir={deploy}",
            ])
        self.assertEqual(rc, 0, err.getvalue())
        self.assertTrue(held["regen"])
        self.assertEqual(held["regen_project"], "alpha")
        self.assertIsNone(self.docker.find_container("mega2-lock-alpha"))
        external = self.base / "wrap-external"
        external_root = external / "secrets" / "beta"
        external_root.mkdir(parents=True)
        os.environ["MEGA2_DEPLOY_DIR"] = str(external)
        held["probe"] = 0
        err = io.StringIO()
        with redirect_stderr(err):
            rc = app.main([
                "cli",
                "--non-interactive",
                "--mode",
                "storage-only",
                "--set",
                "deployment.project_name=beta",
                "--set",
                f"deployment.deploy_dir={external}",
                "--set",
                "database.mode=external",
                "--secret-file",
                f"database.external_mega2_url={mega2}",
                "--secret-file",
                f"database.external_admin_url={admin}",
                "--unset",
                "images.redis",
            ])
        self.assertEqual(rc, 0, err.getvalue())
        self.assertTrue(held["external"])
        self.assertIn("images.redis", held["unset"])
        self.assertGreaterEqual(held["probe_before_install"], 1)
        self.assertFalse(held["auth_during_probe"])
        self.assertTrue(held["auth_before_install"])
        self.assertIsNone(self.docker.find_container("mega2-lock-beta"))
        self.assertTrue((external_root / "deployment-manifest.json").is_file())

        refused = self.base / "wrap-refuse"
        refused_root = refused / "secrets" / "gamma"
        refused_root.mkdir(parents=True)
        gamma_manifest = manifest.manifest_path(refused_root)
        manifest.sync_manifest_durable(
            gamma_manifest,
            manifest.new_manifest("dep-gamma", "gamma", str(refused_root)),
        )
        manifest.pending_sync_path(gamma_manifest).write_text("{}", encoding="utf-8")
        real_fsync_dir = manifest.fsync_dir

        def fail_dir_sync(parent):
            raise OSError("directory sync still failing")

        manifest.fsync_dir = fail_dir_sync
        self.addCleanup(lambda: setattr(manifest, "fsync_dir", real_fsync_dir))
        os.environ["MEGA2_DEPLOY_DIR"] = str(refused)
        held["regen"] = False
        held["external"] = False
        err = io.StringIO()
        with redirect_stderr(err):
            rc = app.main([
                "cli",
                "--non-interactive",
                "--regenerate-secrets",
                "--set",
                "deployment.project_name=gamma",
                "--set",
                f"deployment.deploy_dir={refused}",
            ])
        manifest.fsync_dir = real_fsync_dir
        self.assertNotEqual(rc, 0)
        self.assertFalse(held["regen"])
        self.assertIn("MANIFEST_DIR_SYNC_PENDING", err.getvalue())
        self.assertTrue(manifest.manifest_sync_pending(gamma_manifest))
        self.assertIsNone(self.docker.find_container("mega2-auth-gamma"))

        def refuse_probe(state):
            raise secrets_mgr.Refusal("AMBIGUOUS_VOLUME_OWNERSHIP")

        app._run_secrets_dry_run_probe = refuse_probe
        held["external"] = False
        refused_ext = self.base / "wrap-refuse-ext"
        refused_ext_root = refused_ext / "secrets" / "delta"
        refused_ext_root.mkdir(parents=True)
        os.environ["MEGA2_DEPLOY_DIR"] = str(refused_ext)
        err = io.StringIO()
        with redirect_stderr(err):
            rc = app.main([
                "cli",
                "--non-interactive",
                "--mode",
                "storage-only",
                "--set",
                "deployment.project_name=delta",
                "--set",
                f"deployment.deploy_dir={refused_ext}",
                "--set",
                "database.mode=external",
                "--secret-file",
                f"database.external_mega2_url={mega2}",
                "--secret-file",
                f"database.external_admin_url={admin}",
            ])
        self.assertNotEqual(rc, 0)
        self.assertFalse(held["external"])
        self.assertIn("AMBIGUOUS_VOLUME_OWNERSHIP", err.getvalue())
        self.assertFalse((refused_ext_root / "deployment-manifest.json").exists())
        self.assertIsNone(self.docker.find_container("mega2-auth-delta"))
        self.assertNotIn("mega2-auth-delta", self.docker.volumes)


    def test_dl15_credentials_and_schema_fields_fail_closed(self):
        path = manifest.manifest_path(self.root)
        for payload in (
            {"env": {"REDIS_PASS": "fictional"}},
            {"note": "PGPASSWORD=fictional"},
            {"note": "MEGA2_ADMIN_PASSWORD=hunter2"},
            {"note": "passwd=hunter2"},
            {"note": "password: hunter2"},
            {"note": "--password hunter2"},
            {"note": "postgres://app:p/w@db/x"},
            {"note": "postgres://db/x?sslpassword=abc"},
            {"note": "Authorization: Bearer abc"},
        ):
            doc = manifest.new_manifest("dep-1", "alpha", str(self.root))
            doc.update(payload)
            with self.assertRaises(manifest.AuthorityError) as caught:
                manifest.sync_manifest_durable(path, doc, fsync_parent=lambda parent: None)
            self.assertEqual(caught.exception.code, "MANIFEST_PLAINTEXT_CREDENTIAL", payload)
            self.assertFalse(path.exists())
        extra = manifest.new_manifest("dep-1", "alpha", str(self.root))
        extra["env"] = {"COLOR": "blue"}
        with self.assertRaises(manifest.AuthorityError) as caught_schema:
            manifest.validate_manifest(extra)
        self.assertEqual(caught_schema.exception.code, "MANIFEST_CORRUPT")
        written = self.anchored()
        raw = json.loads(manifest.manifest_path(self.root).read_text(encoding="utf-8"))
        raw.pop("challenge_state")
        manifest.manifest_path(self.root).write_text(json.dumps(raw), encoding="utf-8")
        denied = manifest.inspect_local_write_authority(
            None, "wipe", read_only=True, docker=self.docker, authority_root=self.root, project="alpha"
        )
        self.assertFalse(denied["allowed"])
        self.assertEqual(denied["error"]["code"], "MANIFEST_CORRUPT")
        self.assertNotEqual(written["challenge_state"], "missing")

    def test_dl15_schema0_contract_physical_path_and_scope_only_marker(self):
        schema_root = self.base / "secrets" / "phys"
        schema_root.mkdir(parents=True)
        link = self.base / "secrets-link"
        link.symlink_to(schema_root)
        bind_parent = self.base / "ro-parent"
        bind_parent.mkdir()
        real = bind_parent / "postgres"
        real.mkdir()
        info_stat = real.stat()
        manifest.scope_path(schema_root).write_text(
            json.dumps(
                {
                    "authority_schema": 0,
                    "project": "phys",
                    "authority_root": str(schema_root.resolve()),
                    "binds": [
                        {
                            "role": "postgres",
                            "realpath": str(real),
                            "dev": info_stat.st_dev,
                            "ino": info_stat.st_ino,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        bind_parent.chmod(0o500)
        self.addCleanup(lambda: bind_parent.chmod(0o700))
        allowed = manifest.inspect_local_write_authority(
            None, "deploy", read_only=True, docker=FakeDocker(), authority_root=link, project="phys"
        )
        self.assertTrue(allowed["allowed"], allowed)
        self.assertEqual(allowed["state"], "adopt_schema0")
        bind_parent.chmod(0o700)
        missing = manifest.inspect_local_write_authority(
            None, "deploy", read_only=True, docker=FakeDocker(), authority_root=schema_root, project="phys"
        )
        self.assertFalse(missing["allowed"])
        scope = json.loads(manifest.scope_path(schema_root).read_text(encoding="utf-8"))
        scope.pop("binds")
        manifest.scope_path(schema_root).write_text(json.dumps(scope), encoding="utf-8")
        absent = manifest.inspect_local_write_authority(
            None, "deploy", read_only=True, docker=FakeDocker(), authority_root=schema_root, project="phys"
        )
        self.assertFalse(absent["allowed"])
        self.assertEqual(absent["error"]["code"], "AUTHORITY_CONFLICT")

    def test_dl15_pull_is_only_initial_deploy_without_local_candidates(self):
        local = FakeDocker()
        local.add_image("nginx:stable-alpine")
        local.shell["nginx:stable-alpine"] = False
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.resolve_anchor_image("alpha", local, allow_pull=True)
        self.assertEqual(caught.exception.code, "ANCHOR_IMAGE_UNSUPPORTED")
        self.assertFalse(any(call[:2] == ("image", "pull") for call in local.calls))
        self.docker.add_image("nginx:stable-alpine")
        env = {"HOME": str(self.base), "MEGA2_LOCAL_AUTHORITY_DIR": str(self.local_auth), "PATH": "/usr/bin:/bin"}
        fresh = self.base / "secrets" / "wipepull"
        fresh.mkdir(parents=True)
        (fresh / "postgres.env").write_text("POSTGRES_PASSWORD=x\n", encoding="utf-8")
        with manifest.WriteAuthoritySession(
            "wipe", "wipepull", docker=self.docker, environ=env, authority_root=fresh, deploy_images={"nginx": "nginx:stable-alpine"}
        ):
            self.assertTrue(manifest.manifest_path(fresh).is_file())
        self.assertFalse(any(call[:2] == ("image", "pull") for call in self.docker.calls))

    def test_dl15_daemon_down_does_not_create_or_chmod(self):
        self.docker.daemon_error = "connection refused"
        missing = self.base / "secrets" / "absent-root"
        with self.assertRaises(manifest.AuthorityError) as caught:
            with manifest.WriteAuthoritySession(
                "deploy", "absent-root", docker=self.docker, authority_root=missing, anchor_image="nginx:stable-alpine"
            ):
                raise AssertionError("daemon down must not enter")
        self.assertEqual(caught.exception.code, "DAEMON_UNREACHABLE")
        self.assertFalse(missing.exists())
        existing = self.base / "secrets" / "modekeep"
        existing.mkdir()
        existing.chmod(0o750)
        self.docker.calls.clear()
        with self.assertRaises(manifest.AuthorityError):
            with manifest.WriteAuthoritySession(
                "deploy", "modekeep", docker=self.docker, authority_root=existing, anchor_image="nginx:stable-alpine"
            ):
                raise AssertionError("daemon down must not enter")
        self.assertEqual(stat.S_IMODE(existing.stat().st_mode), 0o750)
        self.assertEqual(mutating_calls(self.docker.calls), [])

    def test_dl15_release_keeps_container_when_identity_changes(self):
        self.docker.add_image("nginx:stable-alpine")
        handle = manifest.acquire_lock(
            "alpha", self.root, self.docker, "nginx:stable-alpine", self.owner(), token="a" * 64
        )
        self.docker.containers[handle.cid]["Name"] = "/renamed"
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.release_lock(handle, self.docker)
        self.assertEqual(caught.exception.code, "LOCK_IDENTITY_MISMATCH")
        self.assertIn(handle.cid, self.docker.containers)
        self.assertFalse(any(call and call[0] == "rm" for call in self.docker.calls))

    def test_dl15_same_hostname_different_boot_does_not_steal(self):
        labels = {
            "com.mega2.lock_token": "b" * 64,
            "com.mega2.owner_host_id": "worker",
            "com.mega2.owner_boot_id": "boot-A",
            "com.mega2.owner_pid": "555",
            "com.mega2.owner_pid_starttime": "111",
            "com.mega2.authority_root": str(self.root),
        }
        live_id = self.docker.add_container("mega2-lock-alpha", labels=labels)
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.acquire_lock(
                "alpha",
                self.root,
                self.docker,
                "nginx:stable-alpine",
                self.owner(host_id="worker", boot_id="boot-B", pid=555, pid_starttime="111"),
                token="c" * 64,
                attempts=1,
                probe=lambda pid: (True, "111"),
            )
        self.assertEqual(caught.exception.code, "LOCK_REMOTE")
        self.assertIn(live_id, self.docker.containers)
        self.assertFalse(any(call and call[0] == "rm" for call in self.docker.calls))

    def test_dl15_precommit_refusal_leaves_no_adoption(self):
        self.docker.add_image("nginx:stable-alpine")
        fresh = self.base / "secrets" / "late"

        def refuse(_info):
            raise manifest.AuthorityError("ROTATION_REQUIRED", "retained data needs an explicit rotation")

        with self.assertRaises(manifest.AuthorityError) as caught:
            with manifest.WriteAuthoritySession(
                "deploy",
                "late",
                docker=self.docker,
                authority_root=fresh,
                anchor_image="nginx:stable-alpine",
                precommit=refuse,
            ):
                raise AssertionError("refused precommit must not enter")
        self.assertEqual(caught.exception.code, "ROTATION_REQUIRED")
        self.assertFalse(manifest.manifest_path(fresh).exists())
        self.assertFalse(manifest.claim_intent_path(fresh).exists())
        self.assertIsNone(self.docker.find_container("mega2-auth-late"))
        self.assertNotIn("mega2-auth-late", self.docker.volumes)
        self.assertIsNone(self.docker.find_container("mega2-lock-late"))

    def test_dl15_empty_wipe_does_not_adopt(self):
        deploy = self.base / "empty-wipe"
        deploy.mkdir()
        self.docker.add_image("nginx:stable-alpine")
        previous = manifest.DockerClient
        manifest.DockerClient = lambda: self.docker
        self.addCleanup(lambda: setattr(manifest, "DockerClient", previous))
        err = io.StringIO()
        rc = app.cli_main(
            ["wipe", "--yes", "--confirm-wipe", "--non-interactive", "--set", "deployment.project_name=typo"],
            environ={
                "HOME": str(self.base),
                "MEGA2_DEPLOY_DIR": str(deploy),
                "MEGA2_LOCAL_AUTHORITY_DIR": str(self.local_auth),
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            },
            stderr=err,
            stdout=io.StringIO(),
            wipe_runner=lambda command, **kwargs: (_ for _ in ()).throw(AssertionError("runner must not be called")),
        )
        self.assertEqual(rc, 2, err.getvalue())
        self.assertIn("WIPE_PROJECT_NOT_FOUND", err.getvalue())
        self.assertFalse((deploy / "secrets" / "typo" / "deployment-manifest.json").exists())
        self.assertIsNone(self.docker.find_container("mega2-auth-typo"))
        self.assertNotIn("mega2-auth-typo", self.docker.volumes)

    def test_dl15_auth_anchor_argv_is_a_running_readonly_pin(self):
        argv = manifest.auth_run_argv("alpha", "dep-1", str(self.root), "nginx:stable-alpine")
        self.assertIn("--restart=always", argv)
        self.assertIn("--read-only", argv)
        self.assertIn("--network", argv)
        self.assertEqual(argv[argv.index("--network") + 1], "none")
        mount = argv[argv.index("--mount") + 1]
        self.assertIn("type=volume", mount)
        self.assertIn("source=mega2-auth-alpha", mount)
        self.assertIn("target=/var/run/mega2-authority-pin", mount)
        self.assertIn("readonly", mount)
        self.assertIn("volume-label=com.mega2.deployment_id=dep-1", mount)
        self.assertIn("volume-label=com.mega2.authority_root=" + str(self.root), mount)
        self.assertEqual(argv[-1], manifest.LOCK_LOOP)
        self.assertIn("while :; do sleep 3600", argv[-1])
        self.assertNotEqual(argv[-1], "exit 0")
        self.assertEqual(
            manifest.compose_authority_reference("alpha"),
            "mega2-auth-alpha:/var/run/mega2-authority-pin:ro",
        )

    def test_dl15_docker_client_uses_one_environment(self):
        seen = {}

        def fake_run(argv, **kwargs):
            seen["env"] = kwargs.get("env")
            class Proc:
                returncode = 0
                stdout = "24.0.0\n"
                stderr = ""
            return Proc()

        original = subprocess.run
        subprocess.run = fake_run
        try:
            client = manifest.DockerClient(environ={"DOCKER_HOST": "tcp://daemon-b:2375", "PATH": "/usr/bin:/bin"})
            rc, out, err = client.run("version", "--format", "{{.Server.Version}}")
        finally:
            subprocess.run = original
        self.assertEqual(rc, 0)
        self.assertEqual(out.strip(), "24.0.0")
        self.assertEqual(err, "")
        self.assertEqual(seen["env"]["DOCKER_HOST"], "tcp://daemon-b:2375")

    def test_dl15_failure_does_not_unlink_another_sessions_lock(self):
        import fcntl
        self.docker.daemon_error = "Cannot connect to the Docker daemon"
        lock_path = self.root / ".lock"
        held = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(held, fcntl.LOCK_EX)
        before = lock_path.stat().st_ino
        try:
            with self.assertRaises(manifest.AuthorityError) as caught:
                with manifest.WriteAuthoritySession(
                    "deploy", "alpha", docker=self.docker, authority_root=self.root, anchor_image="nginx:stable-alpine"
                ):
                    raise AssertionError("daemon refusal must not enter")
            self.assertEqual(caught.exception.code, "DAEMON_UNREACHABLE")
            self.assertTrue(lock_path.is_file())
            self.assertEqual(lock_path.stat().st_ino, before)
            contender = os.open(str(lock_path), os.O_RDWR)
            try:
                self.assertEqual(lock_path.stat().st_ino, before)
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(contender)
        finally:
            fcntl.flock(held, fcntl.LOCK_UN)
            os.close(held)

    def test_dl15_resume_rechecks_compose_ownership(self):
        manifest.write_claim_intent(
            self.root,
            {
                "phase": "claiming",
                "deployment_id": "dep-resume",
                "authority_root": str(self.root),
                "project": "alpha",
                "created_at": "2026-01-01T00:00:00Z",
            },
            fsync_parent=lambda path: None,
        )
        self.docker.add_container(
            "mega2",
            running=True,
            labels={
                "com.docker.compose.project": "alpha",
                "com.docker.compose.service": "mega2",
                "com.mega2.authority_root": "/other/root",
            },
        )
        info = manifest.inspect_local_write_authority(
            None, "deploy", read_only=True, docker=self.docker, authority_root=self.root, project="alpha"
        )
        self.assertFalse(info["allowed"])
        self.assertEqual(info["error"]["code"], "AUTHORITY_CONFLICT")
        self.assertTrue(manifest.claim_intent_path(self.root).is_file())

    def test_dl15_run_only_daemon_probe_is_unproven(self):
        class RunOnly:
            def run(self, *args):
                if args[:2] == ("version", "--format"):
                    return 0, "", ""
                return 1, "", "Error: No such object: x"

        missing = self.base / "secrets" / "run-only"
        with self.assertRaises(manifest.AuthorityError) as caught:
            with manifest.WriteAuthoritySession(
                "deploy", "run-only", docker=RunOnly(), authority_root=missing, anchor_image="nginx:stable-alpine"
            ):
                raise AssertionError("unproven daemon must not enter")
        self.assertEqual(caught.exception.code, "DAEMON_UNREACHABLE")
        self.assertFalse(missing.exists())

    def test_dl15_pull_and_rm_errors_are_not_daemon_unreachable(self):
        pulled = FakeDocker()
        pulled.responses.append((lambda args: args[:2] == ("image", "pull"), (1, "", "unauthorized: authentication required")))
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.resolve_anchor_image(
                "alpha", pulled, allow_pull=True, deploy_images={"nginx": "example.invalid/nginx:missing"}
            )
        self.assertEqual(caught.exception.code, "ANCHOR_IMAGE_UNSUPPORTED")
        busy = FakeDocker()
        labels = {
            "com.mega2.lock_token": "d" * 64,
            "com.mega2.owner_host_id": "same",
            "com.mega2.owner_boot_id": "boot",
            "com.mega2.owner_pid": "9",
            "com.mega2.owner_pid_starttime": "1",
            "com.mega2.authority_root": str(self.root),
        }
        cid = busy.add_container("mega2-lock-alpha", labels=labels)
        busy.add_image("nginx:stable-alpine")
        busy.responses.append((lambda args: args and args[0] == "rm", (1, "", "Error response from daemon: removal of container is already in progress")))
        with self.assertRaises(manifest.AuthorityError) as caught_rm:
            manifest.acquire_lock(
                "alpha",
                self.root,
                busy,
                "nginx:stable-alpine",
                self.owner(host_id="same", boot_id="boot", pid=9, pid_starttime="1"),
                token="e" * 64,
                attempts=1,
                probe=lambda pid: (False, None),
            )
        self.assertEqual(caught_rm.exception.code, "DOCKER_COMMAND_FAILED")
        self.assertIn(cid, busy.containers)

    def test_dl15_installed_entry_live_probe_true_and_false(self):
        from deploy_local.py import secrets_mgr
        deploy = self.base / "live-deploy"
        root = deploy / "secrets" / "alpha"
        root.mkdir(parents=True)
        pg_env = root / "postgres.env"
        pg_env.write_text("POSTGRES_PASSWORD=secret\n", encoding="utf-8")
        pg_env.chmod(0o600)
        self.docker.add_image("nginx:stable-alpine")
        self.docker.add_container(
            "mega2",
            running=True,
            labels={"com.docker.compose.project": "alpha", "com.docker.compose.service": "mega2"},
        )
        previous = manifest.DockerClient
        manifest.DockerClient = lambda *args, **kwargs: self.docker
        self.addCleanup(lambda: setattr(manifest, "DockerClient", previous))
        original = secrets_mgr.live_probe
        calls = {"n": 0, "outcome": False, "password": None}

        def fake_probe(project, values, *, read_only, root=None, address=None):
            calls["n"] += 1
            calls["password"] = values.get("database.password")
            self.assertTrue(read_only)
            self.assertEqual(project, "alpha")
            self.assertEqual(values.get("database.password"), "secret")
            return calls["outcome"]

        secrets_mgr.live_probe = fake_probe
        self.addCleanup(lambda: setattr(secrets_mgr, "live_probe", original))
        env = {
            "HOME": str(self.base),
            "MEGA2_DEPLOY_DIR": str(deploy),
            "MEGA2_LOCAL_AUTHORITY_DIR": str(self.local_auth),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        }
        argv = ["wipe", "--yes", "--confirm-wipe", "--non-interactive", "--set", "deployment.project_name=alpha"]
        err = io.StringIO()
        token = app._INSTALLER_ENTRY.set(True)
        try:
            rc = app.cli_main(argv, environ=env, stderr=err, stdout=io.StringIO(), wipe_runner=lambda *a, **k: 0)
        finally:
            app._INSTALLER_ENTRY.reset(token)
        self.assertEqual(rc, 2, err.getvalue())
        self.assertIn("AUTHORITY_CONFLICT", err.getvalue())
        self.assertFalse((root / "deployment-manifest.json").exists())
        self.assertGreaterEqual(calls["n"], 1)
        calls["outcome"] = True
        calls["n"] = 0
        ran = {"ok": False}

        def runner(*args, **kwargs):
            ran["ok"] = True
            return 0

        err = io.StringIO()
        token = app._INSTALLER_ENTRY.set(True)
        try:
            rc = app.cli_main(argv, environ=env, stderr=err, stdout=io.StringIO(), wipe_runner=runner)
        finally:
            app._INSTALLER_ENTRY.reset(token)
        self.assertEqual(rc, 0, err.getvalue())
        self.assertTrue(ran["ok"])
        self.assertGreaterEqual(calls["n"], 1)

    def test_dl15_wipe_rechecks_vanished_target_under_lock(self):
        deploy = self.base / "vanish"
        root = deploy / "secrets" / "alpha"
        root.mkdir(parents=True)
        marker = root / "postgres.env"
        marker.write_text("POSTGRES_PASSWORD=x\n", encoding="utf-8")
        self.docker.add_image("nginx:stable-alpine")
        previous = manifest.DockerClient
        manifest.DockerClient = lambda *args, **kwargs: self.docker
        self.addCleanup(lambda: setattr(manifest, "DockerClient", previous))
        real_visible = manifest.wipe_target_visible
        seen = {"n": 0}

        def visible(project, authority_root, docker):
            seen["n"] += 1
            if seen["n"] == 1:
                return True
            if marker.exists():
                marker.unlink()
            return real_visible(project, authority_root, docker)

        manifest.wipe_target_visible = visible
        self.addCleanup(lambda: setattr(manifest, "wipe_target_visible", real_visible))
        env = {
            "HOME": str(self.base),
            "MEGA2_DEPLOY_DIR": str(deploy),
            "MEGA2_LOCAL_AUTHORITY_DIR": str(self.local_auth),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        }
        err = io.StringIO()
        token = app._INSTALLER_ENTRY.set(True)
        try:
            rc = app.cli_main(
                ["wipe", "--yes", "--confirm-wipe", "--non-interactive", "--set", "deployment.project_name=alpha"],
                environ=env,
                stderr=err,
                stdout=io.StringIO(),
                wipe_runner=lambda *a, **k: (_ for _ in ()).throw(AssertionError("runner")),
            )
        finally:
            app._INSTALLER_ENTRY.reset(token)
        self.assertEqual(rc, 2, err.getvalue())
        self.assertIn("WIPE_PROJECT_NOT_FOUND", err.getvalue())
        self.assertFalse((root / "deployment-manifest.json").exists())
        self.assertIsNone(self.docker.find_container("mega2-auth-alpha"))


    def test_dl15_real_live_probe_receives_saved_password(self):
        from deploy_local.py import secrets_mgr

        deploy = self.base / "saved-probe"
        root = deploy / "secrets" / "alpha"
        root.mkdir(parents=True)
        pg_env = root / "postgres.env"
        pg_env.write_text("POSTGRES_PASSWORD=RealPw123456\n", encoding="utf-8")
        pg_env.chmod(0o600)
        (root / "deploy-local.compose.yml").write_text("name: alpha\n", encoding="utf-8")
        seen = []
        original = secrets_mgr._verify_pg_auth

        def gate(project, password):
            seen.append(password)
            return password == "RealPw123456"

        secrets_mgr._verify_pg_auth = gate
        self.addCleanup(lambda: setattr(secrets_mgr, "_verify_pg_auth", original))
        state = {
            "values": {
                "deployment.project_name": "alpha",
                "paths.secrets_dir": str(root),
                "database.password": None,
                "database.mode": "local",
            }
        }
        probe = app._authority_live_probe(state)
        try:
            probe()
        except Exception:
            pass
        self.assertEqual(seen, ["RealPw123456"])

    def test_dl15_external_probe_does_not_require_local_postgres(self):
        from deploy_local.py import secrets_mgr

        seen = {"external": 0, "local": 0}
        original_ext = secrets_mgr._verify_external_with_migrator
        original_local = secrets_mgr.live_probe

        def external(values, **kwargs):
            seen["external"] += 1
            return {"ok": True}

        def local(*args, **kwargs):
            seen["local"] += 1
            return False

        secrets_mgr._verify_external_with_migrator = external
        secrets_mgr.live_probe = local
        self.addCleanup(lambda: setattr(secrets_mgr, "_verify_external_with_migrator", original_ext))
        self.addCleanup(lambda: setattr(secrets_mgr, "live_probe", original_local))
        probe = app._authority_live_probe({
            "values": {
                "deployment.project_name": "alpha",
                "paths.secrets_dir": str(self.root),
                "database.mode": "external",
            }
        })
        self.assertTrue(probe())
        self.assertEqual(seen["external"], 1)
        self.assertEqual(seen["local"], 0)

    def test_dl15_authority_live_probe_missing_password_and_stopped_app_flag(self):
        from deploy_local.py import secrets_mgr

        empty_root = self.base / "no-creds"
        empty_root.mkdir(mode=0o700, exist_ok=True)
        # Missing database.password must return False instead of raising KeyError.
        self.assertFalse(manifest.authority_live_probe("alpha", empty_root)())
        self.assertFalse(app._authority_live_probe({"values": {"deployment.project_name": "alpha", "database.mode": "local"}})(authority_root=str(empty_root)))

        # When postgres.env exists, authority_live_probe passes allow_stopped_app=True.
        pw_root = self.base / "pg-only-creds"
        pw_root.mkdir(mode=0o700, exist_ok=True)
        pg_env = pw_root / "postgres.env"
        pg_env.write_text("POSTGRES_PASSWORD=UnitOnlyPw123\n", encoding="utf-8")
        pg_env.chmod(0o600)
        captured = []
        original_live_probe = secrets_mgr.live_probe

        def fake_live_probe(project, values, **kwargs):
            captured.append((project, values.get("database.password"), kwargs.get("allow_stopped_app")))
            return True

        secrets_mgr.live_probe = fake_live_probe
        self.addCleanup(lambda: setattr(secrets_mgr, "live_probe", original_live_probe))
        self.assertTrue(manifest.authority_live_probe("alpha", pw_root)())
        self.assertEqual(captured, [("alpha", "UnitOnlyPw123", True)])

    def test_dl15_pin_services_accepts_present_bare_sha256_id_and_rejects_missing(self):
        id_hex = "a" * 64
        ref = "sha256:" + id_hex
        self.docker.images[id_hex] = {
            "Id": ref,
            "Os": "linux",
            "Architecture": "arm64",
            "Variant": "",
            "RepoTags": ["genedna/mega2:v0.45.16"],
            "RepoDigests": ["genedna/mega2@sha256:" + ("b" * 64)],
        }
        pinned, _report = manifest.pin_services(
            "alpha",
            ["mega2"],
            {"mega2": ref},
            authority_root=self.root,
            docker=self.docker,
            registry=None,
            platform="linux/arm64",
            policy="never",
        )
        self.assertEqual(pinned["mega2"]["image_id"], id_hex)
        self.assertEqual(pinned["mega2"]["digest"], ref)
        manifest.validated_pin_metadata("mega2", pinned["mega2"])

        missing_ref = "sha256:" + ("c" * 64)
        with self.assertRaises(manifest.AuthorityError) as ctx:
            manifest.pin_services(
                "alpha",
                ["mega2"],
                {"mega2": missing_ref},
                authority_root=self.root,
                docker=self.docker,
                registry=None,
                platform="linux/arm64",
                policy="never",
            )
        self.assertEqual(ctx.exception.code, "PINNED_IMAGE_MISSING")

    def test_dl15_v1_wipe_refuses_foreign_business_volume(self):
        self.anchored()
        self.docker.volumes["alpha-pg"] = {
            "Name": "alpha-pg",
            "Labels": {
                "com.docker.compose.project": "alpha",
                "com.mega2.authority_root": "/other",
            },
        }
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.wipe_target_visible("alpha", self.root, self.docker)
        self.assertEqual(caught.exception.code, "AUTHORITY_CONFLICT")
        denied = manifest.inspect_local_write_authority(
            manifest.load_manifest(manifest.manifest_path(self.root)),
            "wipe",
            read_only=True,
            docker=self.docker,
            authority_root=self.root,
            project="alpha",
        )
        self.assertFalse(denied["allowed"])
        self.assertEqual(denied["error"]["code"], "AUTHORITY_CONFLICT")
        calls = []

        def runner(command, **kwargs):
            calls.append(command)
            raise AssertionError("wipe runner must not run")

        previous = manifest.DockerClient
        manifest.DockerClient = lambda *args, **kwargs: self.docker
        self.addCleanup(lambda: setattr(manifest, "DockerClient", previous))
        err = io.StringIO()
        token = app._INSTALLER_ENTRY.set(True)
        try:
            rc = app.cli_main(
                ["wipe", "--yes", "--confirm-wipe", "--non-interactive", "--set", "deployment.project_name=alpha"],
                environ={
                    "HOME": str(self.base),
                    "MEGA2_DEPLOY_DIR": str(self.base),
                    "MEGA2_LOCAL_AUTHORITY_DIR": str(self.local_auth),
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                },
                stderr=err,
                stdout=io.StringIO(),
                wipe_runner=runner,
            )
        finally:
            app._INSTALLER_ENTRY.reset(token)
        self.assertEqual(rc, 2, err.getvalue())
        self.assertIn("AUTHORITY_CONFLICT", err.getvalue())
        self.assertEqual(calls, [])

    def test_dl15_conflicting_local_record_refuses_before_intent(self):
        record_dir = self.local_auth / "alpha"
        record_dir.mkdir()
        record = record_dir / ".mega2-authority.json"
        record.write_text(
            json.dumps({
                "deployment_id": "old-dep",
                "project": "alpha",
                "authority_root": "/other",
                "pin_volume": "mega2-auth-alpha",
                "pin_mount": "/var/run/mega2-authority-pin",
                "readonly": True,
                "compose_reference": "mega2-auth-alpha:/var/run/mega2-authority-pin:ro",
            })
            + "\n",
            encoding="utf-8",
        )
        os.chmod(record, 0o600)
        self.docker.add_image("nginx:stable-alpine")
        denied = manifest.inspect_local_write_authority(
            None, "deploy", read_only=True, docker=self.docker, authority_root=self.root, project="alpha"
        )
        self.assertFalse(denied["allowed"])
        self.assertEqual(denied["error"]["code"], "AUTHORITY_CONFLICT")
        with self.assertRaises(manifest.AuthorityError) as caught:
            with manifest.WriteAuthoritySession(
                "deploy",
                "alpha",
                docker=self.docker,
                authority_root=self.root,
                anchor_image="nginx:stable-alpine",
                environ={"MEGA2_LOCAL_AUTHORITY_DIR": str(self.local_auth)},
            ):
                raise AssertionError("conflicting record must not adopt")
        self.assertEqual(caught.exception.code, "AUTHORITY_CONFLICT")
        self.assertFalse(manifest.claim_intent_path(self.root).exists())
        self.assertIsNone(self.docker.find_container("mega2-auth-alpha"))
        self.assertNotIn("mega2-auth-alpha", self.docker.volumes)

    def test_dl15_nested_pinned_image_credential_is_refused(self):
        path = manifest.manifest_path(self.root)
        doc = manifest.new_manifest("dep-1", "alpha", str(self.root))
        doc["pinned_images"] = {"redis": {"note": "REDIS_PASS=fictional"}}
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.sync_manifest_durable(path, doc, fsync_parent=lambda parent: None)
        self.assertEqual(caught.exception.code, "MANIFEST_PLAINTEXT_CREDENTIAL")
        self.assertFalse(path.exists())

    def test_dl15_prefix0a_resume_keeps_deployment_id(self):
        manifest.write_claim_intent(
            self.root,
            {
                "phase": "claiming",
                "deployment_id": "dep-0a",
                "authority_root": str(self.root),
                "project": "alpha",
                "created_at": "2026-01-01T00:00:00Z",
            },
            fsync_parent=lambda path: None,
        )
        info = manifest.inspect_local_write_authority(
            None, "deploy", read_only=True, docker=self.docker, authority_root=self.root, project="alpha"
        )
        self.assertTrue(info["allowed"])
        self.assertEqual(info["state"], "resume_claim_intent")
        self.assertEqual(info["phase"], "0a")
        self.assertEqual(info["deployment_id"], "dep-0a")
        result = manifest.commit_local_write_authority_adoption(
            info, self.docker, anchor_image="nginx:stable-alpine"
        )
        self.assertEqual(result["manifest"]["deployment_id"], "dep-0a")
        self.assertFalse(manifest.claim_intent_path(self.root).exists())
        override = manifest.authority_compose_override_path(self.root).read_text(encoding="utf-8")
        self.assertIn("mega2-auth-alpha:/var/run/mega2-authority-pin:ro", override)
        self.assertIn("external: true", override)

    def test_dl15_residual_intent_removed_after_manifest_commit(self):
        written = self.anchored()
        manifest.write_claim_intent(
            self.root,
            {
                "phase": "claiming",
                "deployment_id": written["deployment_id"],
                "authority_root": str(self.root),
                "project": "alpha",
                "created_at": "2026-01-01T00:00:00Z",
            },
            fsync_parent=lambda path: None,
        )
        info = manifest.inspect_local_write_authority(
            written, "deploy", read_only=True, docker=self.docker, authority_root=self.root, project="alpha"
        )
        self.assertTrue(info["allowed"])
        manifest.commit_local_write_authority_adoption(info, self.docker)
        self.assertFalse(manifest.claim_intent_path(self.root).exists())

    def test_dl15_repeated_dir_sync_failure_stays_blocked(self):
        path = manifest.manifest_path(self.root)
        doc = manifest.new_manifest("dep-1", "alpha", str(self.root))

        def fail_parent(parent):
            if not path.is_file():
                return manifest.fsync_dir(parent)
            raise OSError("sync failed")

        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.sync_manifest_durable(path, doc, fsync_parent=fail_parent)
        self.assertEqual(caught.exception.code, "MANIFEST_DIR_SYNC_PENDING")
        self.assertTrue(manifest.manifest_sync_pending(path))
        with self.assertRaises(manifest.AuthorityError) as caught2:
            manifest.sync_manifest_durable(path, fsync_parent=fail_parent)
        self.assertEqual(caught2.exception.code, "MANIFEST_DIR_SYNC_PENDING")
        self.assertTrue(manifest.manifest_sync_pending(path))
        blocked = manifest.inspect_local_write_authority(
            manifest.load_manifest(path),
            "deploy",
            read_only=True,
            docker=self.docker,
            authority_root=self.root,
            project="alpha",
        )
        self.assertEqual(blocked["error"]["code"], "MANIFEST_DIR_SYNC_REQUIRED")
        with self.assertRaises(manifest.AuthorityError) as caught3:
            manifest.sync_manifest_durable(path, doc, fsync_parent=lambda parent: None)
        self.assertEqual(caught3.exception.code, "MANIFEST_DIR_SYNC_REQUIRED")

    def test_dl15_default_write_fsyncs_file_and_directory(self):
        import fcntl

        path = manifest.manifest_path(self.root)
        doc = manifest.new_manifest("dep-1", "alpha", str(self.root))
        seen = {"file": 0, "dir": 0}
        opened = {}
        real_open = os.open
        real_close = os.close
        real_fsync = os.fsync
        real_fcntl = fcntl.fcntl

        def tracking_open(target, flags, mode=0o777, *args, **kwargs):
            fd = real_open(target, flags, mode, *args, **kwargs)
            opened[fd] = str(target)
            return fd

        def tracking_close(fd):
            opened.pop(fd, None)
            return real_close(fd)

        def classify(fd):
            target = opened.get(fd)
            if not target:
                return
            if Path(target) == self.root:
                seen["dir"] += 1
            else:
                seen["file"] += 1

        def tracking_fsync(fd):
            classify(fd)
            return real_fsync(fd)

        def tracking_fcntl(fd, cmd, *args):
            if cmd == getattr(fcntl, "F_FULLFSYNC", None):
                classify(fd)
            return real_fcntl(fd, cmd, *args)

        os.open = tracking_open
        os.close = tracking_close
        os.fsync = tracking_fsync
        fcntl.fcntl = tracking_fcntl
        self.addCleanup(lambda: setattr(os, "open", real_open))
        self.addCleanup(lambda: setattr(os, "close", real_close))
        self.addCleanup(lambda: setattr(os, "fsync", real_fsync))
        self.addCleanup(lambda: setattr(fcntl, "fcntl", real_fcntl))
        manifest.sync_manifest_durable(path, doc)
        self.assertGreaterEqual(seen["file"], 1)
        self.assertGreaterEqual(seen["dir"], 1)

    def test_dl15_schema0_running_stack_requires_live_probe(self):
        bind_parent = self.base / "schema0-data"
        bind_parent.mkdir()
        real = bind_parent / "postgres"
        real.mkdir()
        info_stat = real.stat()
        digest = hashlib.sha256(str(real).encode("utf-8")).hexdigest()[:12]
        marker = bind_parent / f".mega2-owner-postgres-{digest}.json"
        marker.write_text(
            json.dumps(
                {
                    "project": "alpha",
                    "role": "postgres",
                    "realpath": str(real),
                    "st_dev": info_stat.st_dev,
                    "st_ino": info_stat.st_ino,
                    "authority_root": str(self.root),
                }
            ),
            encoding="utf-8",
        )
        scope = {
            "authority_schema": 0,
            "project": "alpha",
            "authority_root": str(self.root),
            "binds": [
                {
                    "role": "postgres",
                    "realpath": str(real),
                    "st_dev": info_stat.st_dev,
                    "st_ino": info_stat.st_ino,
                }
            ],
        }
        manifest.scope_path(self.root).write_text(json.dumps(scope), encoding="utf-8")
        self.docker.add_container(
            "alpha-mega2",
            running=True,
            labels={"com.docker.compose.project": "alpha", "com.docker.compose.service": "mega2"},
        )
        denied = manifest.inspect_local_write_authority(
            None,
            "deploy",
            read_only=True,
            docker=self.docker,
            authority_root=self.root,
            project="alpha",
            live_probe=lambda **kwargs: False,
        )
        self.assertFalse(denied["allowed"])
        self.assertEqual(denied["error"]["code"], "AUTHORITY_CONFLICT")
        allowed = manifest.inspect_local_write_authority(
            None,
            "deploy",
            read_only=True,
            docker=self.docker,
            authority_root=self.root,
            project="alpha",
            live_probe=lambda **kwargs: True,
        )
        self.assertTrue(allowed["allowed"])
        self.assertEqual(allowed["state"], "adopt_schema0")

    def test_dl15_symlink_authority_root_matches_local_record(self):
        real = self.base / "real-secrets" / "alpha"
        real.mkdir(parents=True)
        link_parent = self.base / "link-secrets"
        link_parent.symlink_to(real.parent)
        link = link_parent / "alpha"
        self.root = real
        written = self.anchored()
        manifest.verify_local_authority_record(
            written["deployment_id"], "alpha", str(link)
        )
        self.assertEqual(written["project"], "alpha")

    def test_dl15_missing_ps_is_unknown(self):
        real_run = manifest.subprocess.run
        real_path = manifest.Path
        proc_stat = f"/proc/{os.getpid()}/stat"

        class MissingProcPath(type(real_path())):
            def exists(self, *, follow_symlinks=True):
                if str(self) == proc_stat:
                    return False
                return super().exists(follow_symlinks=follow_symlinks)

        def missing(argv, **kwargs):
            raise FileNotFoundError("ps")

        manifest.subprocess.run = missing
        manifest.Path = MissingProcPath
        self.addCleanup(lambda: setattr(manifest.subprocess, "run", real_run))
        self.addCleanup(lambda: setattr(manifest, "Path", real_path))
        exists, started = manifest.process_state(os.getpid())
        self.assertTrue(exists)
        self.assertIsNone(started)

    def test_dl15_reconcile_missing_project_creates_nothing(self):
        missing = self.base / "secrets" / "typo"
        out = io.StringIO()
        with redirect_stdout(out):
            rc = manifest.cli(["reconcile", "--authority-root", str(missing), "--project", "typo"])
        self.assertEqual(rc, 3)
        self.assertFalse(missing.exists())
        self.assertIn("AUTHORITY_CONFLICT", out.getvalue())

    def test_dl15_wizard_pending_marker_blocks_replaced_compose(self):
        deploy = self.base / "wizard-deploy"
        root = deploy / "secrets" / "alpha"
        root.mkdir(parents=True)
        manifest.pending_sync_path(manifest.manifest_path(root)).write_text("{}", encoding="utf-8")
        script = CARD / "scripts" / "deploy_local" / "sh_40_ops.sh"
        recorder = self.base / "compose-calls"
        bash = f"""
set -e
PROJECT=alpha
DEPLOY_DIR={deploy}
VOLUME_ACTION=wipe
source {script}
docker_compose() {{ printf 'seed %s\\n' "$*" >> {recorder}; }}
tui_run() {{ "$@"; }}
apply_stack() {{ tui_run docker_compose down -v; }}
:
docker_compose() {{ printf '%s\\n' "$*" >> {recorder}; }}
if apply_stack; then
  echo UNGUARDED
  exit 1
fi
if [[ -f {recorder} ]]; then
  echo RECORDER
  exit 1
fi
echo GUARDED
"""
        proc = subprocess.run(["bash", "-c", bash], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("GUARDED", proc.stdout)
        self.assertFalse(recorder.exists())

    def test_dl15_main_cli_enables_installer_guard(self):
        self.anchored(state="cutover-frozen")
        previous = manifest.DockerClient
        manifest.DockerClient = lambda *args, **kwargs: self.docker
        self.addCleanup(lambda: setattr(manifest, "DockerClient", previous))
        saved = {
            key: os.environ.get(key)
            for key in ("HOME", "MEGA2_DEPLOY_DIR", "MEGA2_LOCAL_AUTHORITY_DIR")
        }

        def restore_env():
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

        self.addCleanup(restore_env)
        os.environ["HOME"] = str(self.base)
        os.environ["MEGA2_DEPLOY_DIR"] = str(self.base)
        os.environ["MEGA2_LOCAL_AUTHORITY_DIR"] = str(self.local_auth)
        err = io.StringIO()
        with redirect_stderr(err):
            rc = app.main([
                "cli",
                "wipe",
                "--yes",
                "--confirm-wipe",
                "--non-interactive",
                "--set",
                "deployment.project_name=alpha",
            ])
        self.assertNotEqual(rc, 0)
        self.assertIn("AUTHORITY_STATE_BLOCKED", err.getvalue())
        self.assertTrue(manifest.manifest_path(self.root).is_file())
        self.assertIsNone(self.docker.find_container("mega2-lock-alpha"))

    def test_dl15_lock_requires_running_always_policy(self):
        self.docker.add_image("nginx:stable-alpine")
        original = self.docker.run_container

        def stopped(args):
            rc, out, err = original(args)
            container = self.docker.find_container(out.strip())
            container["State"]["Running"] = False
            return rc, out, err

        self.docker.run_container = stopped
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.acquire_lock("alpha", self.root, self.docker, "nginx:stable-alpine", self.owner())
        self.assertEqual(caught.exception.code, "LOCK_IDENTITY_MISMATCH")
        self.docker.containers.clear()

        def bad_policy(args):
            rc, out, err = original(args)
            container = self.docker.find_container(out.strip())
            container["HostConfig"]["RestartPolicy"]["Name"] = "no"
            return rc, out, err

        self.docker.run_container = bad_policy
        with self.assertRaises(manifest.AuthorityError) as caught_policy:
            manifest.acquire_lock("alpha", self.root, self.docker, "nginx:stable-alpine", self.owner())
        self.assertEqual(caught_policy.exception.code, "LOCK_IDENTITY_MISMATCH")

    def test_dl15_compose_override_is_attached_to_docker_compose(self):
        self.anchored()
        deploy = self.base
        script = CARD / "scripts" / "deploy_local" / "sh_40_ops.sh"
        recorder = self.base / "compose-override-slot"
        bash = f"""
set -e
PROJECT=alpha
DEPLOY_DIR={deploy}
source {script}
docker_compose() {{ printf '%s\\n' "${{EXTRA_BOOTSTRAP_COMPOSE:-}}" "${{DL59_PULL_NEVER_FILE:-}}" >> {recorder}; }}
tui_run() {{ "$@"; }}
apply_stack() {{ :; }}
:
docker_compose config
"""
        proc = subprocess.run(["bash", "-c", bash], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        recorded = recorder.read_text(encoding="utf-8")
        override = manifest.authority_compose_override_path(self.root)
        self.assertTrue(override.is_file())
        self.assertIn(str(override), recorded)
        text = override.read_text(encoding="utf-8")
        self.assertIn("mega2-auth-alpha:/var/run/mega2-authority-pin:ro", text)
        self.assertIn("external: true", text)


class ShellEntryPointTests(unittest.TestCase):
    """The sh_40_ops.sh adapters stay reachable as a real entry point."""

    def test_dl15_shell_entry_point_dispatches(self):
        sh = CARD / "scripts" / "deploy_local" / "sh_40_ops.sh"
        proc = subprocess.run(["bash", str(sh), "manifest", "version"], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["schema_version"], 1)

    def test_standalone_manifest_saved_probe_values_reads_env_files(self):
        manifest_py = CARD / "scripts" / "deploy_local" / "py" / "manifest.py"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "secrets" / "alpha"
            root.mkdir(parents=True)
            root.chmod(0o700)
            pg_env = root / "postgres.env"
            pg_env.write_text("POSTGRES_PASSWORD=pg-secret-test\n", encoding="utf-8")
            pg_env.chmod(0o600)
            rustfs_env = root / "rustfs.env"
            rustfs_env.write_text(
                "RUSTFS_ACCESS_KEY=rf-access-test\nRUSTFS_SECRET_KEY=rf-secret-test\n",
                encoding="utf-8",
            )
            rustfs_env.chmod(0o600)
            snippet = (
                "import importlib.util, json, sys\n"
                "spec = importlib.util.spec_from_file_location('manifest_standalone', sys.argv[1])\n"
                "mod = importlib.util.module_from_spec(spec)\n"
                "spec.loader.exec_module(mod)\n"
                "print(json.dumps(mod._saved_probe_values('alpha', sys.argv[2])))\n"
            )
            proc = subprocess.run(
                [sys.executable, "-I", "-B", "-c", snippet, str(manifest_py), str(root)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            values = json.loads(proc.stdout)
            self.assertEqual(values.get("database.password"), "pg-secret-test")
            self.assertEqual(values.get("secrets.rustfs_access_key"), "rf-access-test")
            self.assertEqual(values.get("secrets.rustfs_secret_key"), "rf-secret-test")


class RunJobPromptTests(unittest.TestCase):
    """app.run_job handles Docker Compose v2.40.3 legacy volume mismatch prompts safely."""

    def test_run_job_strips_compose_volume_mismatch_prompt(self):
        from unittest.mock import patch

        cid = hexid("job-ok")
        image = "sha256:" + hexid("img")
        engine_calls = []
        created = False

        def fake_engine(*args):
            nonlocal created
            engine_calls.append(args)
            if args[:2] == ("ps", "-aq"):
                return cid if created else ""
            if args == ("logs", cid):
                return "job-log-output"
            if args == ("rm", "-v", cid):
                created = False
                return cid
            raise AssertionError(f"unexpected engine call: {args!r}")

        def fake_inspect(kind, ref):
            self.assertEqual((kind, ref), ("container", cid))
            return {
                "Id": cid,
                "Image": image,
                "State": {"Running": False, "OOMKilled": False},
                "Config": {
                    "Labels": {
                        "com.docker.compose.project": "alpha",
                        "com.docker.compose.service": "mega2-data-migrate",
                    }
                },
            }

        def fake_compose(*_args):
            nonlocal created
            created = True
            return (
                'Volume "alpha_mega2-data" exists but doesn\'t match configuration '
                f"in compose file. Recreate (data will be lost)?{cid}"
            )

        wait_calls = []

        def fake_check_output(cmd, **_kwargs):
            wait_calls.append(cmd)
            return "0\n"

        with (
            patch.object(app, "engine", side_effect=fake_engine),
            patch.object(app, "inspect_resource", side_effect=fake_inspect),
            patch.object(app.subprocess, "check_output", side_effect=fake_check_output),
        ):
            logs = app.run_job(fake_compose, "alpha", "mega2-data-migrate", image)

        self.assertEqual(logs, "job-log-output")
        self.assertEqual(len(wait_calls), 1)
        self.assertEqual(wait_calls[0][-2:], ["wait", cid])
        self.assertIn(("rm", "-v", cid), engine_calls)

    def test_run_job_still_rejects_arbitrary_stdout_prefix(self):
        from unittest.mock import patch

        cid = hexid("job-bad")
        image = "sha256:" + hexid("img")
        engine_calls = []
        created = False

        def fake_engine(*args):
            nonlocal created
            engine_calls.append(args)
            if args[:2] == ("ps", "-aq"):
                return cid if created else ""
            if args == ("rm", "-v", cid):
                created = False
                return cid
            raise AssertionError(f"unexpected engine call: {args!r}")

        def fake_inspect(kind, ref):
            self.assertEqual((kind, ref), ("container", cid))
            return {
                "Id": cid,
                "Image": image,
                "State": {"Running": False, "OOMKilled": False},
                "Config": {
                    "Labels": {
                        "com.docker.compose.project": "alpha",
                        "com.docker.compose.service": "mega2-data-migrate",
                    }
                },
            }

        def fake_compose(*_args):
            nonlocal created
            created = True
            return f"unexpected output\n{cid}"

        with (
            patch.object(app, "engine", side_effect=fake_engine),
            patch.object(app, "inspect_resource", side_effect=fake_inspect),
        ):
            with self.assertRaises(ValueError) as caught:
                app.run_job(fake_compose, "alpha", "mega2-data-migrate", image)

        self.assertIn("Unexpected one-off job", str(caught.exception))
        self.assertIn(("rm", "-v", cid), engine_calls)


if __name__ == "__main__":
    unittest.main()
