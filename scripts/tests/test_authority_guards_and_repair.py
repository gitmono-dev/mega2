"""DL-58 tests: unproven volumes, residual fences, status and authority repair."""

import hashlib
import os
import signal
import io
import json
import stat
import subprocess
import sys
import tempfile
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

    def add_project_container(self, project, service, image_id, running=True):
        labels = {"com.docker.compose.project": project, "com.docker.compose.service": service}
        cid = self.add_container(f"{project}-{service}-1", image=image_id, labels=labels, running=running)
        return cid

    def pin_image(self, project, service, image_id, tag_exists=True):
        tag = f"mega2-active/{project}/{service}:current"
        self.images["id:" + image_id] = {"Id": image_id, "RepoTags": [], "RepoDigests": []}
        if tag_exists:
            self.images[tag] = {"Id": image_id, "RepoTags": [tag], "RepoDigests": []}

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
        if head == "volume" and len(args) >= 2 and args[1] == "create":
            name = args[args.index("--name") + 1]
            labels = dict()
            for index, item in enumerate(args):
                if item == "--label":
                    key, _, value = args[index + 1].partition("=")
                    labels[key] = value
            self.volumes[name] = {"Name": name, "Labels": labels, "Content": "unchanged"}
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
        if head == "image" and len(args) >= 2 and args[1] == "rm":
            ref = args[-1]
            removed = False
            for key in list(self.images):
                image = self.images[key]
                tags = image.get("RepoTags") or []
                if key == ref or ref in tags or image.get("Id") == ref:
                    self.images.pop(key, None)
                    removed = True
            if not removed:
                return 1, "", "Error: No such image: " + ref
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
            if len(args) > 1 and args[1] == "restore-db":
                return 1, "", 'unknown docker command: "compose restore-db"'
            return 0, "", ""
        if head == "update":
            container = self.find_container(args[-1])
            if container is None:
                return 1, "", "Error: No such container"
            for item in args:
                if item.startswith("--restart="):
                    policy = item.split("=", 1)[1]
                    name, _, retry = policy.partition(":")
                    container["HostConfig"]["RestartPolicy"]["Name"] = name
                    if retry:
                        container["HostConfig"]["RestartPolicy"]["MaximumRetryCount"] = int(retry)
            return 0, args[-1], ""
        return 0, "", ""

    def run_container(self, args):
        if "--rm" in args:
            image = args[args.index("--entrypoint") + 2]
            return (0, "", "") if self.shell.get(image, True) else (127, "", "no sleep")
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
        self.containers[cid] = {
            "Id": cid,
            "Name": "/" + name,
            "Image": image,
            "Config": {"Image": image, "Labels": labels},
            "State": {"Running": True},
            "HostConfig": {"RestartPolicy": {"Name": "always"}},
            "Mounts": mounts,
        }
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


def service_snapshot(service, cid, **overrides):
    snapshot = {
        "service": service,
        "existed": True,
        "cid": cid,
        "image_ref": "example/%s:latest" % service,
        "image_id": "sha256:" + "b" * 64,
        "repo_digests": ["example/%s@sha256:" % service + "c" * 64],
        "rollback_tag": "mega2-rollback/alpha/%s:tx1" % service,
        "rendered_compose_sha256": "d" * 64,
        "was_running": True,
        "restart_policy": "unless-stopped",
        "max_retry_count": 0,
    }
    snapshot.update(overrides)
    return snapshot


class AuthorityGuardTests(unittest.TestCase):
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

    def write_manifest(self, deployment_id="dep-1", project="alpha", state="clean", grant=None, pinned=None):
        doc = manifest.new_manifest(deployment_id, project, str(self.root), now="2026-01-01T00:00:00Z")
        doc["challenge_state"] = state
        doc["active_grant"] = grant
        if pinned is not None:
            doc["pinned_images"] = pinned
        return manifest.sync_manifest_durable(
            manifest.manifest_path(self.root), doc, fsync_parent=lambda path: None
        )

    def anchors(self, deployment_id="dep-1", project="alpha"):
        labels = manifest.expected_labels(project, deployment_id, str(self.root))
        volume_name = "mega2-auth-" + project
        self.docker.volumes[volume_name] = {"Name": volume_name, "Labels": labels, "Content": "unchanged"}
        return labels

    def ready_v1(self, deployment_id="dep-1", project="alpha"):
        doc = self.write_manifest(deployment_id=deployment_id, project=project)
        labels = self.anchors(deployment_id=deployment_id, project=project)
        self.docker.add_container(
            "mega2-auth-" + project,
            labels=labels,
            mounts=[{
                "Type": "volume",
                "Name": "mega2-auth-" + project,
                "Destination": "/var/run/mega2-authority-pin",
                "RW": False,
            }],
        )
        self.docker.add_image("nginx:stable-alpine")
        manifest.establish_local_authority_record(
            deployment_id, project, str(self.root), self.docker, fsync_parent=lambda path: None
        )
        return doc

    def stamp_service(self, cid, service, image_id=None, project="alpha"):
        image_id = image_id or ("sha256:" + "b" * 64)
        container = self.docker.containers[cid]
        container["Image"] = image_id
        container["Config"]["Image"] = image_id
        container["Config"]["Labels"] = {
            "com.docker.compose.project": project,
            "com.docker.compose.service": service,
        }
        return cid

    def ensure_local_record(self, deployment_id="dep-1", project="alpha"):
        manifest.establish_local_authority_record(
            deployment_id, project, str(self.root), self.docker, fsync_parent=lambda path: None
        )

    def write_intent(self, deployment_id="dep-1", project="alpha"):
        manifest.write_claim_intent(
            self.root,
            {
                "phase": "claiming",
                "deployment_id": deployment_id,
                "authority_root": str(self.root),
                "project": project,
                "created_at": "2026-01-01T00:00:00Z",
            },
            fsync_parent=lambda path: None,
        )

    def lock_names(self):
        return [container["Name"] for container in self.docker.containers.values() if "mega2-lock-" in container["Name"]]

    # ---- Prefix 0d / 0e -------------------------------------------------

    def test_dl58_prefix0d_and_0e_unproven_volume_kept(self):
        self.write_intent()
        labels = manifest.expected_labels("alpha", "dep-1", str(self.root))
        volume_name = "mega2-auth-alpha"
        self.docker.volumes[volume_name] = {"Name": volume_name, "Labels": {}, "Content": "precious"}
        auth_cid = self.docker.add_container(
            "mega2-auth-alpha",
            labels=labels,
            mounts=[{"Type": "volume", "Name": volume_name, "RW": False}],
        )
        info = manifest.inspect_local_write_authority(
            None, "deploy", read_only=True, docker=self.docker, authority_root=self.root, project="alpha"
        )
        self.assertFalse(info["allowed"])
        self.assertEqual(info["error"]["code"], "AUTHORITY_UNPROVEN_VOLUME")
        message = info["error"]["message"]
        self.assertIn("docker volume inspect mega2-auth-alpha", message)
        self.assertIn("docker rm -f " + auth_cid, message)
        self.assertIn("docker volume rm mega2-auth-alpha", message)
        self.assertIn("-p", message)
        self.assertIn(auth_cid, self.docker.containers)
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.commit_local_write_authority_adoption(
                info, self.docker, anchor_image="nginx:stable-alpine", fsync_parent=lambda path: None
            )
        self.assertEqual(caught.exception.code, "AUTHORITY_UNPROVEN_VOLUME")
        self.assertEqual(self.docker.volumes[volume_name]["Content"], "precious")
        self.assertNotIn(("volume", "rm", volume_name), self.docker.calls)
        self.assertFalse(any(call and call[0] == "rm" for call in self.docker.calls))

        orphan = FakeDocker()
        orphan.volumes[volume_name] = {"Name": volume_name, "Labels": {}, "Content": "precious"}
        info_0e = manifest.inspect_local_write_authority(
            None, "deploy", read_only=True, docker=orphan, authority_root=self.root, project="alpha"
        )
        self.assertEqual(info_0e["error"]["code"], "AUTHORITY_UNPROVEN_VOLUME")
        self.assertIn("docker volume inspect mega2-auth-alpha", info_0e["error"]["message"])
        self.assertIn("docker volume rm mega2-auth-alpha", info_0e["error"]["message"])
        self.assertNotIn("docker rm -f", info_0e["error"]["message"])
        self.assertIn("-p", info_0e["error"]["message"])
        with self.assertRaises(manifest.AuthorityError) as caught_0e:
            manifest.commit_local_write_authority_adoption(
                info_0e, orphan, anchor_image="nginx:stable-alpine", fsync_parent=lambda path: None
            )
        self.assertEqual(caught_0e.exception.code, "AUTHORITY_UNPROVEN_VOLUME")
        self.assertEqual(orphan.volumes[volume_name]["Content"], "precious")
        self.assertFalse(any(call and call[0] in ("rm", "run") for call in orphan.calls))

    def test_dl58_orphan_anchors_without_intent_conflict(self):
        labels = manifest.expected_labels("alpha", "dep-1", str(self.root))
        self.docker.volumes["mega2-auth-alpha"] = {"Name": "mega2-auth-alpha", "Labels": labels}
        info = manifest.inspect_local_write_authority(
            None, "deploy", read_only=True, docker=self.docker, authority_root=self.root, project="alpha"
        )
        self.assertEqual(info["error"]["code"], "AUTHORITY_CONFLICT")
        self.assertIn("mega2-auth-alpha", self.docker.volumes)
        self.assertFalse(any(call and call[0] == "rm" for call in self.docker.calls))
        self.assertEqual(mutating_calls(self.docker.calls), [])

    # ---- residual fences ------------------------------------------------

    def test_dl58_residual_fence_state_matrix(self):
        artifacts = [
            ("backup-fence-state.json", None),
            ("update-fence-state.json", None),
            ("restore-fence-state.json", None),
            ("pre_freeze_state.json", None),
            ("rollback-compose-tx.yml", None),
            ("candidate-compose-tx.yml", None),
            (None, "mega2-rollback/alpha/mega2:tx"),
            (None, "mega2-candidate/alpha/mega2:tx"),
        ]
        for filename, tag in artifacts:
            with self.subTest(filename=filename, tag=tag):
                for path in list(self.root.iterdir()):
                    if path.is_symlink() or path.is_file():
                        path.unlink()
                docker = FakeDocker()
                if tag:
                    docker.images[tag] = {"Id": docker.next_id(), "RepoTags": [tag], "RepoDigests": []}
                else:
                    (self.root / filename).write_text("{}", encoding="utf-8")
                info = manifest.inspect_local_write_authority(
                    None, "deploy", read_only=True, docker=docker, authority_root=self.root, project="alpha"
                )
                self.assertFalse(info["allowed"])
                self.assertEqual(info["error"]["code"], "RESIDUAL_FENCE_STATE")
                self.assertEqual(mutating_calls(docker.calls), [])
        for path in list(self.root.iterdir()):
            if path.is_symlink() or path.is_file():
                path.unlink()
        (self.root / "update-fence-state.json").write_text("{}", encoding="utf-8")
        self.assertTrue(manifest.residual_fence_state(self.root, "update", project="alpha"))
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.check_residual_fence_state(self.root, "backup", project="alpha")
        self.assertEqual(caught.exception.code, "RESIDUAL_FENCE_STATE")
        (self.root / "update-fence-state.json").unlink()
        (self.root / "pre_freeze_state.json").write_text("{}", encoding="utf-8")
        self.assertTrue(manifest.residual_fence_state(self.root, "migrate_export", project="alpha"))
        self.assertTrue(manifest.residual_fence_state(self.root, "migrate_unfreeze", project="alpha"))
        self.assertTrue(manifest.residual_fence_state(self.root, "deploy", project="alpha"))
        dangling = self.root / "backup-fence-state.json"
        (self.root / "pre_freeze_state.json").unlink()
        os.symlink(str(self.root / "missing-fence.json"), str(dangling))
        self.assertTrue(manifest.residual_fence_state(self.root, "deploy", project="alpha"))
        dangling.unlink()
        os.symlink(str(self.root / "missing-compose.yml"), str(self.root / "rollback-compose-z.yml"))
        self.assertTrue(manifest.residual_fence_state(self.root, "deploy", project="alpha"))

    def test_dl58_crash_reentry_keeps_recorded_restart_baseline(self):
        (self.root / "update-fence-state.json").write_text(
            json.dumps({"phase": "fencing_services_and_db"}), encoding="utf-8"
        )
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.entry_fence_guard(self.root, "backup", docker=self.docker, project="alpha")
        self.assertEqual(caught.exception.code, "RESIDUAL_FENCE_STATE")
        self.assertEqual(mutating_calls(self.docker.calls), [])
        self.assertFalse(any(call and call[0] in ("inspect", "ps") for call in self.docker.calls))
        snapshot = service_snapshot("mega2", "a" * 64, max_retry_count=3)
        baseline = manifest.snapshot_baseline(snapshot)
        self.assertEqual(baseline["restart_policy"], "unless-stopped")
        self.assertEqual(baseline["max_retry_count"], 3)
        self.assertTrue(baseline["was_running"])
        incomplete = dict(snapshot)
        incomplete.pop("restart_policy")
        with self.assertRaises(manifest.AuthorityError) as caught_missing:
            manifest.snapshot_baseline(incomplete)
        self.assertEqual(caught_missing.exception.code, "MANIFEST_CORRUPT")
        (self.root / "update-fence-state.json").write_text(
            json.dumps({
                "op": "update",
                "project": "alpha",
                "authority_root": str(self.root),
                "phase": "fencing_services_and_db",
            }),
            encoding="utf-8",
        )
        with self.assertRaises(manifest.AuthorityError) as caught_barrier:
            manifest.resume_fence_reentry(self.root, "update", self.docker, "alpha")
        self.assertEqual(caught_barrier.exception.code, "MANIFEST_CORRUPT")
        self.assertTrue((self.root / "update-fence-state.json").exists())

    def test_dl58_pre_freeze_recovery_ops_do_not_unlink_baseline(self):
        record = {
            "op": "migrate_export",
            "project": "alpha",
            "authority_root": str(self.root),
            "mounts": [1],
        }
        (self.root / "pre_freeze_state.json").write_text(json.dumps(record), encoding="utf-8")
        self.assertTrue(manifest.residual_fence_state(self.root, "migrate_export", project="alpha"))
        self.assertEqual(manifest.residual_fence_state(self.root, "migrate_unfreeze", project="alpha"), [])
        result = manifest.resume_fence_reentry(self.root, "migrate_unfreeze", self.docker, "alpha")
        self.assertFalse(result["barrier_lifted"])
        self.assertTrue((self.root / "pre_freeze_state.json").is_file())
        self.assertTrue(manifest.residual_fence_state(self.root, "migrate_drill_cleanup", project="alpha"))

    def test_dl122_pre_freeze_recovery_ops_own_recorded_rollback_artifacts(self):
        tx_id = "tx-freeze-122"
        compose_name = f"rollback-compose-{tx_id}.yml"
        own_tag = f"mega2-rollback/alpha/{tx_id}:mega2"
        foreign_tag = "mega2-rollback/alpha/foreign:mega2"
        (self.root / compose_name).write_text("services: {}\n", encoding="utf-8")
        record = {
            "op": "migrate_export",
            "project": "alpha",
            "authority_root": str(self.root),
            "tx_id": tx_id,
            "rollback_compose": compose_name,
            "services": {
                "mega2": {"rollback_tag": own_tag},
            },
        }
        (self.root / "pre_freeze_state.json").write_text(json.dumps(record), encoding="utf-8")
        self.docker.images[own_tag] = {"Id": self.docker.next_id(), "RepoTags": [own_tag], "RepoDigests": []}
        for op in ("migrate_unfreeze", "migrate_unfreeze_revoke"):
            self.assertEqual(
                manifest.residual_fence_state(self.root, op, docker=self.docker, project="alpha"),
                [],
                msg=f"{op} should recognize freeze rollback artifacts",
            )
        self.docker.images[foreign_tag] = {"Id": self.docker.next_id(), "RepoTags": [foreign_tag], "RepoDigests": []}
        for op in ("migrate_unfreeze", "migrate_unfreeze_revoke"):
            residual = manifest.residual_fence_state(self.root, op, docker=self.docker, project="alpha")
            self.assertEqual(residual, [{"kind": "tag", "ref": foreign_tag}])

    # ---- status ---------------------------------------------------------

    def test_dl58_status_classification_matrix(self):
        names = ("mega2", "postgres", "redis", "rustfs", "website-db-init", "megaui-next")
        ids = {name: hexid("img-" + name) for name in names}
        pinned = {
            name: {
                "image_ref": f"example/{name}:latest",
                "image_id": ids[name],
                "digest": "sha256:" + hexid("digest-" + name),
            }
            for name in ids
        }
        doc = self.write_manifest(pinned=pinned)
        self.docker.pin_image("alpha", "mega2", ids["mega2"])
        self.docker.add_project_container("alpha", "mega2", ids["mega2"])
        self.docker.pin_image("alpha", "postgres", ids["postgres"])
        self.docker.add_project_container("alpha", "postgres", ids["redis"])
        self.docker.pin_image("alpha", "redis", ids["redis"])
        self.docker.pin_image("alpha", "rustfs", ids["rustfs"], tag_exists=False)
        self.docker.pin_image("alpha", "website-db-init", ids["website-db-init"])
        wrong_id = hexid("img-website-wrong")
        self.docker.images["mega2-active/alpha/website-db-init:current"] = {
            "Id": wrong_id,
            "RepoTags": ["mega2-active/alpha/website-db-init:current"],
            "RepoDigests": [],
        }
        live_web = self.docker.add_project_container("alpha", "megaui-next", ids["megaui-next"])
        before = mutating_calls(self.docker.calls)
        report = manifest.deployment_status(doc, docker=self.docker)
        self.assertEqual(before, mutating_calls(self.docker.calls))
        services = report["services"]
        self.assertEqual(services["mega2"]["classification"], "in_sync")
        self.assertEqual(services["postgres"]["classification"], "image_id_drift")
        self.assertEqual(services["redis"]["classification"], "container_missing")
        self.assertEqual(services["rustfs"]["classification"], "current_tag_missing")
        self.assertEqual(services["website-db-init"]["classification"], "current_tag_redirected")
        self.assertEqual(services["megaui-next"]["classification"], "pinned_image_missing")
        self.assertEqual(services["megaui-next"]["container_state"], "running")
        self.assertEqual(services["megaui-next"]["container_id"], live_web)
        self.assertEqual(report["overall"], "drift")
        drifted = manifest.deployment_status(
            doc, docker=self.docker, config_refs={"mega2": "example/mega2:other"}
        )
        self.assertEqual(drifted["services"]["mega2"]["classification"], "config_ref_drift")

    def test_dl58_status_maps_real_compose_service_names(self):
        names = ("megaui-next", "website-db-init", "megaui-collab", "nginx")
        ids = {name: hexid("cfg-" + name) for name in names}
        pinned = {
            name: {"image_ref": "example/%s:old" % name, "image_id": ids[name], "digest": "sha256:" + hexid(name)}
            for name in names
        }
        doc = self.write_manifest(pinned=pinned)
        for name in names:
            self.docker.pin_image("alpha", name, ids[name])
            self.docker.add_project_container("alpha", name, ids[name])
        state = {
            "values": {
                "images.megaui_next": "example/megaui-next:new",
                "images.website_db_init": "example/website-db-init:new",
                "images.megaui_collab": "example/megaui-collab:new",
                "images.nginx": "example/nginx:new",
            }
        }
        (self.base / "deploy-state.json").write_text(json.dumps(state), encoding="utf-8")
        refs = manifest.load_config_refs(self.root)
        report = manifest.deployment_status(doc, docker=self.docker, config_refs=refs)
        for name in names:
            self.assertEqual(report["services"][name]["classification"], "config_ref_drift")
        self.assertEqual(refs["megaui-next"], "example/megaui-next:new")
        self.assertEqual(refs["nginx"], "example/nginx:new")

    # ---- authority repair ----------------------------------------------

    def test_dl58_authority_repair_consistent_rebuilds(self):
        doc = self.write_manifest()
        labels = self.anchors()
        self.ensure_local_record()
        cid = self.docker.add_container(
            "mega2-auth-alpha",
            labels=labels,
            mounts=[{
                "Type": "volume",
                "Name": "mega2-auth-alpha",
                "Destination": "/var/run/mega2-authority-pin",
                "RW": False,
            }],
        )
        self.docker.add_image("nginx:stable-alpine")
        self.docker.containers.pop(cid)
        result = manifest.authority_repair(
            self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine"
        )
        self.assertEqual(result["repaired"], ["container"])
        self.assertEqual(result["manifest"]["authority_tx_id"], doc["authority_tx_id"])
        containers = [c for c in self.docker.containers.values() if c["Name"] == "/mega2-auth-alpha"]
        self.assertEqual(len(containers), 1)
        self.assertTrue(containers[0]["State"]["Running"])
        self.assertEqual(containers[0]["Config"]["Labels"], labels)
        self.docker.volumes.clear()
        self.docker.containers.clear()
        fresh = FakeDocker()
        fresh.volumes.clear()
        self.docker = fresh
        self.docker.add_image("nginx:stable-alpine")
        result2 = manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(result2["repaired"], ["volume", "container"])
        self.assertIn("mega2-auth-alpha", self.docker.volumes)
        self.assertEqual(
            manifest.load_manifest(manifest.manifest_path(self.root))["authority_tx_id"], doc["authority_tx_id"]
        )

    def test_dl58_authority_repair_conflict_zero_repairs(self):
        self.write_manifest()
        self.anchors()
        self.ensure_local_record()
        foreign = {
            "phase": "claiming",
            "deployment_id": "dep-other",
            "authority_root": str(self.root),
            "project": "alpha",
            "created_at": "2026-01-01T00:00:00Z",
        }
        manifest.write_claim_intent(self.root, foreign, fsync_parent=lambda path: None)
        before = len(self.docker.calls)
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(caught.exception.code, "AUTHORITY_CONFLICT")
        self.assertEqual(mutating_calls(self.docker.calls[before:]), [])
        self.assertEqual(self.docker.volumes["mega2-auth-alpha"]["Content"], "unchanged")
        self.assertEqual(list(self.docker.containers), [])
        manifest.claim_intent_path(self.root).unlink()
        self.docker.volumes["mega2-auth-alpha"]["Labels"] = manifest.expected_labels("alpha", "other", "/elsewhere")
        with self.assertRaises(manifest.AuthorityError) as caught2:
            manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(caught2.exception.code, "AUTHORITY_CONFLICT")
        self.assertEqual(self.docker.volumes["mega2-auth-alpha"]["Content"], "unchanged")
        self.assertEqual(mutating_calls(self.docker.calls[before:]), [])

    def test_dl58_repair_rejects_schema0_deployment_id_and_empty_host_json(self):
        self.write_manifest()
        self.anchors()
        self.ensure_local_record()
        (self.root / ".mega2-scope.json").write_text(
            json.dumps({
                "authority_schema": 0,
                "project": "alpha",
                "authority_root": str(self.root),
                "deployment_id": "dep-other",
                "binds": [],
            }),
            encoding="utf-8",
        )
        before = list(self.docker.calls)
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(caught.exception.code, "AUTHORITY_CONFLICT")
        self.assertEqual(mutating_calls(self.docker.calls[len(before):]), [])
        (self.root / ".mega2-scope.json").unlink()
        host = self.local_auth / "alpha" / ".mega2-authority.json"
        host.parent.mkdir(parents=True, exist_ok=True)
        host.write_text("{}", encoding="utf-8")
        os.chmod(host, 0o600)
        before = list(self.docker.calls)
        with self.assertRaises(manifest.AuthorityError) as caught_host:
            manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(caught_host.exception.code, "AUTHORITY_CONFLICT")
        self.assertEqual(mutating_calls(self.docker.calls[len(before):]), [])
        self.assertEqual(list(self.docker.containers), [])

    # ---- authority unlock ----------------------------------------------

    def test_dl58_authority_unlock_guards(self):
        token = "a" * 64
        labels = {
            "com.mega2.lock_token": token,
            "com.mega2.owner_host_id": "host-a",
            "com.mega2.owner_boot_id": "boot-1",
            "com.mega2.owner_pid": "555",
            "com.mega2.owner_pid_starttime": "111",
            "com.mega2.authority_root": str(self.root),
        }
        owner = {"host_id": "host-a", "boot_id": "boot-1"}
        lock_id = self.docker.add_container("mega2-lock-alpha", labels=labels)
        result = manifest.authority_unlock(
            self.root,
            lock_id,
            token,
            self.docker,
            project="alpha",
            owner=owner,
            process_probe=lambda pid: (False, None),
        )
        self.assertEqual(result["released"], lock_id)
        self.assertIn(("rm", "-f", lock_id), self.docker.calls)
        self.assertNotIn(lock_id, self.docker.containers)

        for probe_result, code in (((True, "111"), "LOCK_HELD"),):
            fresh = FakeDocker()
            cid = fresh.add_container("mega2-lock-alpha", labels=labels)
            with self.assertRaises(manifest.AuthorityError) as caught:
                manifest.authority_unlock(
                    self.root, cid, token, fresh, owner=owner, process_probe=lambda pid, r=probe_result: r
                )
            self.assertEqual(caught.exception.code, code)
            self.assertIn(cid, fresh.containers)
            self.assertFalse(any(call and call[0] == "rm" for call in fresh.calls))

        wrong = FakeDocker()
        cid = wrong.add_container("mega2-lock-alpha", labels=labels)
        with self.assertRaises(manifest.AuthorityError) as caught_token:
            manifest.authority_unlock(
                self.root, cid, "b" * 64, wrong, owner=owner, process_probe=lambda pid: (False, None)
            )
        self.assertEqual(caught_token.exception.code, "LOCK_TOKEN_MISMATCH")
        self.assertIn(cid, wrong.containers)
        with self.assertRaises(manifest.AuthorityError) as caught_id:
            manifest.authority_unlock(
                self.root, "mega2-lock-alpha", token, wrong, owner=owner, process_probe=lambda pid: (False, None)
            )
        self.assertEqual(caught_id.exception.code, "LOCK_IDENTITY_MISMATCH")
        with self.assertRaises(manifest.AuthorityError) as caught_missing:
            manifest.authority_unlock(
                self.root, "f" * 64, token, wrong, owner=owner, process_probe=lambda pid: (False, None)
            )
        self.assertEqual(caught_missing.exception.code, "LOCK_NOT_FOUND")

    # ---- CLI and shell surface -----------------------------------------

    def test_dl58_cli_status_and_authority_surface(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(app.main(["manifest", "version"]), 0)
        self.assertEqual(json.loads(out.getvalue())["schema_version"], 1)
        parser = manifest._cli_parser()
        args = parser.parse_args(
            ["authority", "unlock", "--authority-root", "/tmp/x", "--lock-id", "a" * 64, "--lock-token", "b" * 64]
        )
        self.assertEqual(args.action, "unlock")
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.authority_unlock("/tmp/x", "a" * 64, "b" * 64, FakeDocker())
        self.assertEqual(caught.exception.code, "LOCK_NOT_FOUND")
        sh = CARD / "scripts" / "deploy_local" / "sh_40_ops.sh"
        script = (
            "source \"$1\"; "
            "dl_manifest() { printf 'manifest:%s\\n' \"$*\"; }; "
            "dl_status --json; dl_authority repair --authority-root /tmp/x; "
            "if dl_authority bogus 2>/dev/null; then exit 9; else printf 'refused\\n'; fi"
        )
        proc = subprocess.run(["bash", "-c", script, "bash", str(sh)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = proc.stdout.strip().splitlines()
        self.assertTrue(lines[0].startswith("manifest:status "))
        self.assertIn("--json", lines[0])
        self.assertIn("authority repair", lines[1])
        self.assertIn("--authority-root /tmp/x", lines[1])
        self.assertEqual(lines[2], "refused")
        err = io.StringIO()
        rc = manifest.cli(["authority"])
        self.assertEqual(rc, 2)
        bundled = subprocess.run(
            ["bash", str(CARD / "deploy-local.sh"), "authority"],
            capture_output=True,
            text=True,
            env={
                "HOME": str(self.base),
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "MEGA2_DEPLOY_DIR": str(self.base),
                "TMPDIR": os.environ.get("TMPDIR", str(self.base)),
            },
        )
        self.assertEqual(bundled.returncode, 2, bundled.stderr)
        self.assertNotEqual(bundled.returncode, 0)

    def test_dl58_authority_unlock_refuses_real_sigstop_process_and_project_mismatch(self):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            exists, starttime = manifest.process_state(proc.pid)
            self.assertTrue(exists)
            os.kill(proc.pid, signal.SIGSTOP)
            owner = manifest.host_identity()
            token = "c" * 64
            labels = {
                "com.mega2.lock_token": token,
                "com.mega2.owner_host_id": owner["host_id"],
                "com.mega2.owner_boot_id": owner["boot_id"],
                "com.mega2.owner_pid": str(proc.pid),
                "com.mega2.owner_pid_starttime": str(starttime or ""),
                "com.mega2.authority_root": str(self.root),
            }
            cid = self.docker.add_container("mega2-lock-alpha", labels=labels)
            with self.assertRaises(manifest.AuthorityError) as caught:
                manifest.authority_unlock(
                    self.root, cid, token, self.docker, project="alpha", owner=owner
                )
            self.assertEqual(caught.exception.code, "LOCK_HELD")
            self.assertIn(cid, self.docker.containers)
            with self.assertRaises(manifest.AuthorityError) as caught_proj:
                manifest.authority_unlock(
                    self.root, cid, token, self.docker, project="other", owner=owner, process_probe=lambda p: (False, None)
                )
            self.assertEqual(caught_proj.exception.code, "LOCK_IDENTITY_MISMATCH")
        finally:
            try:
                os.kill(proc.pid, signal.SIGCONT)
            except ProcessLookupError:
                pass
            proc.terminate()
            proc.wait(timeout=5)

    def test_dl58_repair_holds_lock_and_refuses_residual_and_identity_conflicts(self):
        self.write_manifest()
        self.anchors()
        self.ensure_local_record()
        (self.root / "backup-fence-state.json").write_text("{}", encoding="utf-8")
        before = list(self.docker.calls)
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(caught.exception.code, "RESIDUAL_FENCE_STATE")
        self.assertEqual(mutating_calls(self.docker.calls[len(before):]), [])
        (self.root / "backup-fence-state.json").unlink()
        manifest.write_claim_intent(
            self.root,
            {
                "phase": "claiming",
                "deployment_id": "dep-1",
                "authority_root": "/elsewhere",
                "project": "alpha",
                "created_at": "2026-01-01T00:00:00Z",
            },
            fsync_parent=lambda path: None,
        )
        before = list(self.docker.calls)
        with self.assertRaises(manifest.AuthorityError) as caught_root:
            manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(caught_root.exception.code, "AUTHORITY_CONFLICT")
        self.assertEqual(mutating_calls(self.docker.calls[len(before):]), [])
        manifest.claim_intent_path(self.root).unlink()
        (self.root / ".mega2-scope.json").write_text(
            json.dumps(
                {
                    "authority_schema": 1,
                    "project": "alpha",
                    "authority_root": str(self.root),
                    "deployment_id": "dep-other",
                }
            ),
            encoding="utf-8",
        )
        before = list(self.docker.calls)
        with self.assertRaises(manifest.AuthorityError) as caught_scope:
            manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(caught_scope.exception.code, "AUTHORITY_CONFLICT")
        self.assertEqual(mutating_calls(self.docker.calls[len(before):]), [])
        (self.root / ".mega2-scope.json").unlink()
        pending = manifest.pending_sync_path(manifest.manifest_path(self.root))
        pending.write_text("pending\n", encoding="utf-8")
        before = list(self.docker.calls)
        with self.assertRaises(manifest.AuthorityError) as caught_pending:
            manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(caught_pending.exception.code, "MANIFEST_DIR_SYNC_REQUIRED")
        self.assertEqual(mutating_calls(self.docker.calls[len(before):]), [])
        pending.unlink()
        seen = {"locked": False}
        original = manifest.acquire_lock

        def wrapped(*args, **kwargs):
            seen["locked"] = True
            return original(*args, **kwargs)

        manifest.acquire_lock = wrapped
        self.addCleanup(lambda: setattr(manifest, "acquire_lock", original))
        self.docker.add_image("nginx:stable-alpine")
        labels = manifest.expected_labels("alpha", "dep-1", str(self.root))
        self.docker.add_container(
            "mega2-auth-alpha",
            labels=labels,
            mounts=[{
                "Type": "volume",
                "Name": "mega2-auth-alpha",
                "Destination": "/var/run/mega2-authority-pin",
                "RW": False,
            }],
        )
        result = manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertTrue(seen["locked"])
        self.assertEqual(result["repaired"], [])
        self.assertEqual(self.lock_names(), [])

    def test_dl58_repair_typed_inspect_recreates_container_beside_shared_volume(self):
        self.write_manifest()
        labels = self.anchors()
        self.ensure_local_record()
        self.docker.add_image("nginx:stable-alpine")
        self.docker.responses = [
            (
                lambda args: args[:1] == ("inspect",) and "--type" not in args and args[-1] == "mega2-auth-alpha",
                (0, json.dumps([self.docker.volumes["mega2-auth-alpha"]]), ""),
            )
        ]
        result = manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(result["repaired"], ["container"])
        created = [c for c in self.docker.containers.values() if c["Name"] == "/mega2-auth-alpha"]
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0]["Config"]["Labels"], labels)
        typed = [call for call in self.docker.calls if call[:3] == ("inspect", "--type", "container")]
        self.assertTrue(typed)

    def test_dl58_repair_restarts_stopped_auth_container(self):
        self.ready_v1()
        auth = self.docker.find_container("mega2-auth-alpha")
        auth["State"]["Running"] = False
        result = manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(result["repaired"], ["container"])
        self.assertTrue(self.docker.find_container("mega2-auth-alpha")["State"]["Running"])

    def test_dl58_unlock_requires_name_root_and_owner_labels(self):
        token = "a" * 64
        owner = {"host_id": "host-a", "boot_id": "boot-1"}
        bare = self.docker.add_container("unrelated", labels={"com.mega2.lock_token": token})
        with self.assertRaises(manifest.AuthorityError) as caught_name:
            manifest.authority_unlock(
                self.root, bare, token, self.docker, owner=owner, process_probe=lambda pid: (False, None)
            )
        self.assertEqual(caught_name.exception.code, "LOCK_IDENTITY_MISMATCH")
        self.assertIn(bare, self.docker.containers)
        self.assertFalse(any(call and call[0] == "rm" for call in self.docker.calls))
        labels = {
            "com.mega2.lock_token": token,
            "com.mega2.owner_boot_id": "boot-1",
            "com.mega2.owner_pid": "555",
            "com.mega2.authority_root": str(self.root),
        }
        missing_host = self.docker.add_container("mega2-lock-alpha", labels=labels)
        with self.assertRaises(manifest.AuthorityError) as caught_host:
            manifest.authority_unlock(
                self.root, missing_host, token, self.docker, project="alpha", owner=owner, process_probe=lambda pid: (False, None)
            )
        self.assertEqual(caught_host.exception.code, "LOCK_IDENTITY_MISMATCH")
        self.assertIn(missing_host, self.docker.containers)
        labels["com.mega2.owner_host_id"] = "old-hostname"
        labels["com.mega2.authority_root"] = "/other/root"
        wrong_root = FakeDocker()
        cid = wrong_root.add_container("mega2-lock-alpha", labels=labels)
        with self.assertRaises(manifest.AuthorityError) as caught_root:
            manifest.authority_unlock(
                self.root, cid, token, wrong_root, project="alpha", owner=owner, process_probe=lambda pid: (False, None)
            )
        self.assertEqual(caught_root.exception.code, "LOCK_IDENTITY_MISMATCH")
        self.assertIn(cid, wrong_root.containers)
        self.assertFalse(any(call and call[0] == "rm" for call in wrong_root.calls))

    def test_dl58_status_exited_ambiguous_malformed_and_config_drift(self):
        image_id = hexid("img-mega2")
        pinned = {"mega2": {"image_ref": "example/mega2:latest", "image_id": image_id, "digest": "sha256:" + hexid("d")}}
        doc = self.write_manifest(pinned=pinned)
        self.docker.pin_image("alpha", "mega2", image_id)
        exited = self.docker.add_project_container("alpha", "mega2", image_id)
        self.docker.containers[exited]["State"]["Running"] = False
        report = manifest.deployment_status(doc, docker=self.docker)
        self.assertEqual(report["services"]["mega2"]["classification"], "container_exited")
        self.assertEqual(report["services"]["mega2"]["container_state"], "exited")
        self.assertNotEqual(report["overall"], "in_sync")
        self.docker.containers[exited]["State"]["Running"] = True
        same = self.docker.add_container(
            "alpha-mega2-2",
            image=image_id,
            labels={"com.docker.compose.project": "alpha", "com.docker.compose.service": "mega2"},
        )
        ambiguous = manifest.deployment_status(doc, docker=self.docker)
        self.assertEqual(ambiguous["services"]["mega2"]["classification"], "ambiguous_containers")
        self.docker.containers.pop(same)
        other = hexid("img-other")
        self.docker.add_project_container("alpha", "mega2", other)
        drifted_ids = manifest.deployment_status(doc, docker=self.docker)
        self.assertEqual(drifted_ids["services"]["mega2"]["classification"], "image_id_drift")
        bad = manifest.load_manifest(manifest.manifest_path(self.root))
        bad["pinned_images"] = {"mega2": None}
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.deployment_status(bad, docker=self.docker)
        self.assertEqual(caught.exception.code, "MANIFEST_CORRUPT")
        state = {"values": {"images.mega2": "example/mega2:other"}}
        (self.base / "deploy-state.json").write_text(json.dumps(state), encoding="utf-8")
        refs = manifest.load_config_refs(self.root)
        self.assertEqual(refs["mega2"], "example/mega2:other")

    def test_dl58_fence_reentry_restores_snapshot_without_unsolicited_db_restore(self):
        cid = self.stamp_service(self.docker.add_container("alpha-mega2-1", running=False), "mega2")
        self.docker.containers[cid]["HostConfig"]["RestartPolicy"]["Name"] = "no"
        snapshot = service_snapshot("mega2", cid)
        (self.root / "update-fence-state.json").write_text(
            json.dumps({
                "op": "update",
                "project": "alpha",
                "authority_root": str(self.root),
                "tx_id": "tx1",
                "services": {"mega2": snapshot},
            }),
            encoding="utf-8",
        )
        (self.root / "candidate-compose-other.yml").write_text("services: {}\n", encoding="utf-8")
        self.assertTrue(manifest.residual_fence_state(self.root, "update", docker=self.docker, project="alpha"))
        (self.root / "candidate-compose-other.yml").unlink()
        result = manifest.resume_fence_reentry(self.root, "update", self.docker, "alpha")
        self.assertEqual(result["restored"], ["mega2"])
        self.assertFalse(result["db_restored"])
        self.assertTrue(result["barrier_lifted"])
        self.assertEqual(self.docker.containers[cid]["HostConfig"]["RestartPolicy"]["Name"], "unless-stopped")
        self.assertTrue(self.docker.containers[cid]["State"]["Running"])
        self.assertFalse((self.root / "update-fence-state.json").exists())
        self.assertFalse(any(call and call[0] == "compose" for call in self.docker.calls))

    def test_dl58_reentry_skips_missing_service_and_validates_before_mutation(self):
        cid = self.stamp_service(self.docker.add_container("alpha-mega2-1", running=False), "mega2")
        self.docker.containers[cid]["HostConfig"]["RestartPolicy"]["Name"] = "no"
        fence = {
            "op": "update",
            "project": "alpha",
            "authority_root": str(self.root),
            "phase": "fencing_services_and_db",
            "services": {
                "mega2": service_snapshot("mega2", cid),
                "web": service_snapshot("web", "", existed=False, was_running=False, restart_policy="no"),
            },
        }
        (self.root / "update-fence-state.json").write_text(json.dumps(fence), encoding="utf-8")
        result = manifest.resume_fence_reentry(self.root, "update", self.docker, "alpha")
        self.assertEqual(result["restored"], ["mega2"])
        self.assertTrue(self.docker.containers[cid]["State"]["Running"])
        bad_cid = self.stamp_service(self.docker.add_container("alpha-mega2-bad", running=False), "mega2")
        self.docker.containers[bad_cid]["HostConfig"]["RestartPolicy"]["Name"] = "no"
        broken = {
            "op": "update",
            "project": "alpha",
            "authority_root": str(self.root),
            "phase": "fencing_services_and_db",
            "services": {
                "mega2": service_snapshot("mega2", bad_cid),
                "web": service_snapshot("web", "not-a-container-id"),
            },
        }
        (self.root / "update-fence-state.json").write_text(json.dumps(broken), encoding="utf-8")
        before = list(self.docker.calls)
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.resume_fence_reentry(self.root, "update", self.docker, "alpha")
        self.assertEqual(caught.exception.code, "MANIFEST_CORRUPT")
        self.assertEqual(self.docker.containers[bad_cid]["HostConfig"]["RestartPolicy"]["Name"], "no")
        self.assertFalse(any(call and call[0] in ("update", "start") for call in self.docker.calls[len(before):]))
        self.assertTrue((self.root / "update-fence-state.json").exists())

    def test_dl58_db_restore_stays_fenced_until_provider_and_retry_is_once(self):
        self.write_manifest()
        cid = self.stamp_service(self.docker.add_container("alpha-mega2-1", running=False), "mega2")
        self.docker.containers[cid]["HostConfig"]["RestartPolicy"]["Name"] = "no"
        fence = {
            "op": "update",
            "project": "alpha",
            "authority_root": str(self.root),
            "deployment_id": "dep-1",
            "generation": 0,
            "phase": "stage_b_mutating",
            "db_restore_required": True,
            "db_restored": False,
            "services": {"mega2": service_snapshot("mega2", cid)},
        }
        path = self.root / "update-fence-state.json"
        path.write_text(json.dumps(fence), encoding="utf-8")
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.resume_fence_reentry(self.root, "update", self.docker, "alpha")
        self.assertEqual(caught.exception.code, "DB_RESTORE_REQUIRED")
        self.assertEqual(self.docker.containers[cid]["HostConfig"]["RestartPolicy"]["Name"], "no")
        self.assertFalse(self.docker.containers[cid]["State"]["Running"])
        self.assertTrue(path.exists())
        self.assertFalse(any(call and call[0] == "compose" for call in self.docker.calls))
        calls = {"n": 0}

        def provider(root):
            calls["n"] += 1
            self.assertEqual(self.docker.containers[cid]["HostConfig"]["RestartPolicy"]["Name"], "no")
            self.assertFalse(self.docker.containers[cid]["State"]["Running"])

        original_unlink = Path.unlink

        def flaky_unlink(self_path, *args, **kwargs):
            if self_path == path and calls.get("fail", True):
                calls["fail"] = False
                raise OSError("injected unlink failure")
            return original_unlink(self_path, *args, **kwargs)

        Path.unlink = flaky_unlink
        self.addCleanup(lambda: setattr(Path, "unlink", original_unlink))
        with self.assertRaises(manifest.AuthorityError) as caught_unlink:
            manifest.resume_fence_reentry(self.root, "update", self.docker, "alpha", db_restore=provider)
        self.assertEqual(caught_unlink.exception.code, "RESIDUAL_FENCE_STATE")
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertTrue(saved["db_restored"])
        self.assertEqual(calls["n"], 1)
        result = manifest.resume_fence_reentry(self.root, "update", self.docker, "alpha", db_restore=provider)
        self.assertEqual(calls["n"], 1)
        self.assertTrue(result["db_restored"])
        self.assertTrue(result["barrier_lifted"])
        self.assertFalse(path.exists())
        self.assertTrue(self.docker.containers[cid]["State"]["Running"])

    def test_dl58_session_reentry_allows_owned_rollback_and_unwinds_denial(self):
        self.ready_v1()
        cid = self.stamp_service(self.docker.add_container("alpha-mega2-1", running=False), "mega2")
        self.docker.containers[cid]["HostConfig"]["RestartPolicy"]["Name"] = "no"
        tag = "mega2-rollback/alpha/mega2:tx1"
        self.docker.images[tag] = {"Id": self.docker.next_id(), "RepoTags": [tag], "RepoDigests": []}
        (self.root / "rollback-compose-tx1.yml").write_text("services: {}\n", encoding="utf-8")
        fence = {
            "op": "update",
            "project": "alpha",
            "authority_root": str(self.root),
            "tx_id": "tx1",
            "deployment_id": "dep-1",
            "generation": 0,
            "phase": "fencing_services_and_db",
            "services": {"mega2": service_snapshot("mega2", cid, rollback_tag=tag)},
        }
        (self.root / "update-fence-state.json").write_text(json.dumps(fence), encoding="utf-8")
        with manifest.WriteAuthoritySession(
            "update", "alpha", docker=self.docker, authority_root=self.root, anchor_image="nginx:stable-alpine"
        ):
            self.assertFalse((self.root / "update-fence-state.json").exists())
            self.assertEqual(self.docker.containers[cid]["HostConfig"]["RestartPolicy"]["Name"], "unless-stopped")
            self.assertTrue(self.docker.containers[cid]["State"]["Running"])
        self.assertEqual(self.lock_names(), [])
        self.assertFalse((self.root / "rollback-compose-tx1.yml").exists())
        self.assertNotIn(tag, self.docker.images)
        with manifest.WriteAuthoritySession(
            "update", "alpha", docker=self.docker, authority_root=self.root, anchor_image="nginx:stable-alpine"
        ):
            self.assertTrue(self.lock_names())
        self.assertEqual(self.lock_names(), [])
        (self.root / "backup-fence-state.json").write_text("{}", encoding="utf-8")
        with self.assertRaises(manifest.AuthorityError) as caught:
            with manifest.WriteAuthoritySession(
                "deploy", "alpha", docker=self.docker, authority_root=self.root, anchor_image="nginx:stable-alpine"
            ):
                self.fail("residual fence must deny session entry")
        self.assertEqual(caught.exception.code, "RESIDUAL_FENCE_STATE")
        self.assertEqual(self.lock_names(), [])
        (self.root / "backup-fence-state.json").unlink()
        with manifest.WriteAuthoritySession(
            "deploy", "alpha", docker=self.docker, authority_root=self.root, anchor_image="nginx:stable-alpine"
        ):
            self.assertTrue(self.lock_names())
        self.assertEqual(self.lock_names(), [])
        orphan = "mega2-rollback/alpha/mega2:orphan"
        self.docker.images[orphan] = {"Id": self.docker.next_id(), "RepoTags": [orphan], "RepoDigests": []}
        with self.assertRaises(manifest.AuthorityError) as caught_orphan:
            with manifest.WriteAuthoritySession(
                "update", "alpha", docker=self.docker, authority_root=self.root, anchor_image="nginx:stable-alpine"
            ):
                self.fail("orphan rollback tag must deny session entry")
        self.assertEqual(caught_orphan.exception.code, "RESIDUAL_FENCE_STATE")
        self.assertEqual(self.lock_names(), [])

    def test_dl58_public_cli_defaults_and_json(self):
        image_id = hexid("img-cli")
        pinned = {"mega2": {"image_ref": "example/mega2:latest", "image_id": image_id, "digest": "sha256:" + hexid("cli")}}
        self.write_manifest(pinned=pinned)
        self.docker.pin_image("alpha", "mega2", image_id)
        self.docker.add_project_container("alpha", "mega2", image_id)
        env = {
            "HOME": str(self.base),
            "MEGA2_DEPLOY_DIR": str(self.base),
            "MEGA2_PROJECT": "alpha",
            "MEGA2_LOCAL_AUTHORITY_DIR": str(self.local_auth),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        }
        previous = manifest.DockerClient
        manifest.DockerClient = lambda: self.docker
        self.addCleanup(lambda: setattr(manifest, "DockerClient", previous))
        old = {key: os.environ.get(key) for key in env}
        os.environ.update(env)
        self.addCleanup(lambda: [os.environ.__setitem__(k, v) if v is not None else os.environ.pop(k, None) for k, v in old.items()])
        out = io.StringIO()
        with redirect_stdout(out):
            rc = manifest.cli(["status", "--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["services"]["mega2"]["classification"], "in_sync")
        parser = manifest._cli_parser()
        repair = parser.parse_args(["authority", "repair"])
        self.assertIsNone(repair.authority_root)
        unlock = parser.parse_args(["authority", "unlock", "--lock-id", "a" * 64, "--lock-token", "b" * 64])
        self.assertEqual(unlock.lock_id, "a" * 64)
        err_rc = manifest.cli(["authority", "unlock", "--lock-id", "a" * 64, "--lock-token", "b" * 64])
        self.assertEqual(err_rc, 3)

    def test_dl58_shell_project_flag_does_not_inject_default_root(self):
        sh = CARD / "scripts" / "deploy_local" / "sh_40_ops.sh"
        script = (
            "source \"$1\"; "
            "dl_manifest() { printf '%s\\n' \"$*\"; }; "
            "dl_authority repair --project alpha; "
            "dl_authority unlock --project alpha --lock-id a --lock-token b"
        )
        env = os.environ.copy()
        env["MEGA2_DEPLOY_DIR"] = "/tmp/example"
        env.pop("MEGA2_PROJECT", None)
        env.pop("COMPOSE_PROJECT_NAME", None)
        proc = subprocess.run(["bash", "-c", script, "bash", str(sh)], capture_output=True, text=True, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = proc.stdout.strip().splitlines()
        self.assertEqual(lines[0], "authority repair --project alpha")
        self.assertNotIn("/tmp/example/secrets/mega2", proc.stdout)
        self.assertIn("--project alpha", lines[1])
        docs = (CARD / "docs" / "deployment.md").read_text(encoding="utf-8")
        zh = (CARD / "docs" / "deployment.zh.md").read_text(encoding="utf-8")
        for blob in (docs, zh):
            self.assertIn("RESIDUAL_FENCE_STATE", blob)
            self.assertIn("--lock-id", blob)
            self.assertIn("--lock-token", blob)
            self.assertIn("docker volume inspect", blob)
            self.assertIn("rollback-compose", blob)
            self.assertIn("mega2-rollback", blob)
            self.assertIn("mega2-candidate", blob)
            self.assertIn("fence-state.json", blob)
        self.assertIn("remote owner has exited", docs)
        self.assertIn("远端持有者退出", zh)

    def _owned_fence(self, cid, **extra):
        fence = {
            "op": "update",
            "project": "alpha",
            "authority_root": str(self.root),
            "tx_id": "tx1",
            "deployment_id": "dep-1",
            "generation": 0,
            "phase": "fencing_services_and_db",
            "services": {"mega2": service_snapshot("mega2", cid)},
        }
        fence.update(extra)
        (self.root / "update-fence-state.json").write_text(json.dumps(fence), encoding="utf-8")
        return fence

    def test_dl58_db_restore_uncertain_result_is_not_retried(self):
        self.write_manifest()
        cid = self.stamp_service(self.docker.add_container("alpha-mega2-1", running=False), "mega2")
        self.docker.containers[cid]["HostConfig"]["RestartPolicy"]["Name"] = "no"
        self._owned_fence(cid, phase="stage_b_mutating", db_restore_required=True, db_restored=False)
        path = self.root / "update-fence-state.json"
        calls = {"n": 0}

        def provider(root):
            calls["n"] += 1

        original = manifest._persist_fence_record
        state = {"armed": True}

        def flaky(fence_path, record):
            if state["armed"] and record.get("db_restored") is True:
                state["armed"] = False
                raise OSError("injected persist failure")
            return original(fence_path, record)

        manifest._persist_fence_record = flaky
        self.addCleanup(lambda: setattr(manifest, "_persist_fence_record", original))
        with self.assertRaises(OSError):
            manifest.resume_fence_reentry(self.root, "update", self.docker, "alpha", db_restore=provider)
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertTrue(saved.get("db_restore_started"))
        self.assertFalse(saved.get("db_restored"))
        self.assertEqual(calls["n"], 1)
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.resume_fence_reentry(self.root, "update", self.docker, "alpha", db_restore=provider)
        self.assertEqual(caught.exception.code, "DB_RESTORE_UNCERTAIN")
        self.assertEqual(calls["n"], 1)
        self.assertTrue(path.exists())
        self.assertEqual(self.docker.containers[cid]["HostConfig"]["RestartPolicy"]["Name"], "no")

    def test_dl58_reentry_refuses_unsupported_phases_and_prebarrier_restore(self):
        cid = self.stamp_service(self.docker.add_container("alpha-mega2-1", running=False), "mega2")
        self.docker.containers[cid]["HostConfig"]["RestartPolicy"]["Name"] = "no"
        cases = (
            {"phase": "prepared", "stop_barrier_started": False, "db_restore_required": True},
            {"phase": "stage_b_mutating"},
            {"phase": "updating_intent", "acl_revert_intent": True},
            {"phase": "not-a-real-phase"},
        )
        for extra in cases:
            with self.subTest(extra=extra):
                self._owned_fence(cid, **extra)
                before = list(self.docker.calls)
                with self.assertRaises(manifest.AuthorityError) as caught:
                    manifest.resume_fence_reentry(
                        self.root, "update", self.docker, "alpha", db_restore=lambda root: None
                    )
                self.assertIn(caught.exception.code, ("RESIDUAL_FENCE_STATE", "MANIFEST_CORRUPT"))
                self.assertTrue((self.root / "update-fence-state.json").exists())
                self.assertEqual(self.docker.containers[cid]["HostConfig"]["RestartPolicy"]["Name"], "no")
                self.assertFalse(any(call and call[0] in ("update", "start") for call in self.docker.calls[len(before):]))

    def test_dl58_reentry_rejects_untyped_foreign_and_partial_snapshots(self):
        first = self.stamp_service(self.docker.add_container("alpha-mega2-1", running=False), "mega2")
        second = self.stamp_service(self.docker.add_container("alpha-web-1", running=False), "web")
        self.docker.containers[first]["HostConfig"]["RestartPolicy"]["Name"] = "no"
        self.docker.containers[second]["HostConfig"]["RestartPolicy"]["Name"] = "no"
        cases = []
        bad_retry = {
            "mega2": service_snapshot("mega2", first),
            "web": service_snapshot("web", second, restart_policy="on-failure", max_retry_count="bad"),
        }
        cases.append(bad_retry)
        foreign = {
            "mega2": service_snapshot("mega2", first),
            "web": service_snapshot("web", second),
        }
        cases.append(foreign)
        string_false = {
            "mega2": service_snapshot("mega2", first, was_running="false"),
        }
        cases.append(string_false)
        for index, services in enumerate(cases):
            with self.subTest(index=index):
                if index == 1:
                    self.docker.containers[second]["Config"]["Labels"]["com.docker.compose.project"] = "beta"
                self._owned_fence(first, services=services)
                before = list(self.docker.calls)
                with self.assertRaises(manifest.AuthorityError):
                    manifest.resume_fence_reentry(self.root, "update", self.docker, "alpha")
                self.assertEqual(self.docker.containers[first]["HostConfig"]["RestartPolicy"]["Name"], "no")
                self.assertFalse(any(call and call[0] in ("update", "start") for call in self.docker.calls[len(before):]))
                self.assertTrue((self.root / "update-fence-state.json").exists())
                self.docker.containers[second]["Config"]["Labels"]["com.docker.compose.project"] = "alpha"

    def test_dl58_matching_candidate_is_owned_and_foreign_candidate_is_residual(self):
        self.ready_v1()
        cid = self.stamp_service(self.docker.add_container("alpha-mega2-1", running=False), "mega2")
        self.docker.containers[cid]["HostConfig"]["RestartPolicy"]["Name"] = "no"
        owned = "mega2-candidate/alpha/mega2:tx1"
        self.docker.images[owned] = {"Id": self.docker.next_id(), "RepoTags": [owned], "RepoDigests": []}
        (self.root / "candidate-compose-tx1.yml").write_text("services: {}\n", encoding="utf-8")
        self._owned_fence(cid, phase="stage_a_clone")
        self.assertEqual(manifest.residual_fence_state(self.root, "update", docker=self.docker, project="alpha"), [])
        result = manifest.resume_fence_reentry(self.root, "update", self.docker, "alpha")
        self.assertTrue(result["barrier_lifted"])
        self.assertFalse((self.root / "candidate-compose-tx1.yml").exists())
        self.assertNotIn(owned, self.docker.images)
        foreign = "mega2-candidate/alpha/mega2:other"
        self.docker.images[foreign] = {"Id": self.docker.next_id(), "RepoTags": [foreign], "RepoDigests": []}
        self._owned_fence(cid, phase="stage_a_clone")
        residual = manifest.residual_fence_state(self.root, "update", docker=self.docker, project="alpha")
        self.assertTrue(any(item.get("ref") == foreign for item in residual))
        substituted = service_snapshot("mega2", cid, rollback_tag="mega2-candidate/alpha/mega2:tx1")
        self.docker.images[owned] = {"Id": self.docker.next_id(), "RepoTags": [owned], "RepoDigests": []}
        (self.root / "update-fence-state.json").unlink()
        self.docker.images.pop(foreign, None)
        self._owned_fence(cid, services={"mega2": substituted})
        residual = manifest.residual_fence_state(self.root, "update", docker=self.docker, project="alpha")
        self.assertFalse(any(item.get("ref") == owned for item in residual))

    def test_dl58_repair_rechecks_lock_audits_fallback_and_refuses_bad_container(self):
        self.ready_v1()
        auth = self.docker.find_container("mega2-auth-alpha")
        self.docker.containers.pop(auth["Id"])
        self.docker.volumes.clear()
        original = manifest._repair_preflight
        calls = {"n": 0}

        def drop_lock(*args, **kwargs):
            result = original(*args, **kwargs)
            calls["n"] += 1
            if calls["n"] == 2:
                lock = self.docker.find_container("mega2-lock-alpha")
                if lock is not None:
                    self.docker.containers.pop(lock["Id"], None)
            return result

        manifest._repair_preflight = drop_lock
        self.addCleanup(lambda: setattr(manifest, "_repair_preflight", original))
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(caught.exception.code, "LOCK_IDENTITY_MISMATCH")
        self.assertNotIn("mega2-auth-alpha", self.docker.volumes)
        self.assertFalse(any(c["Name"] == "/mega2-auth-alpha" for c in self.docker.containers.values()))

        manifest._repair_preflight = original
        labels = self.anchors()
        self.docker.add_container(
            "mega2-auth-alpha",
            labels=labels,
            mounts=[{
                "Type": "volume",
                "Name": "mega2-auth-alpha",
                "Destination": "/var/run/mega2-authority-pin",
                "RW": False,
            }],
        )
        self.docker.add_image("nginx:stable-alpine")
        fallback = self.base / ".mega2-local-authority" / "alpha" / ".mega2-authority.json"
        fallback.parent.mkdir(parents=True)
        fallback.write_text(
            json.dumps({
                "deployment_id": "dep-other",
                "project": "alpha",
                "authority_root": str(self.root),
                "pin_volume": "mega2-auth-alpha",
            }),
            encoding="utf-8",
        )
        os.chmod(fallback, 0o600)
        before = list(self.docker.calls)
        with self.assertRaises(manifest.AuthorityError) as caught_fallback:
            manifest.authority_repair(
                self.root,
                "alpha",
                self.docker,
                anchor_image="nginx:stable-alpine",
                environ={"MEGA2_LOCAL_AUTHORITY_DIR": str(self.local_auth), "MEGA2_DEPLOY_DIR": str(self.base), "HOME": str(self.base)},
                deploy_dir=str(self.base),
            )
        self.assertEqual(caught_fallback.exception.code, "AUTHORITY_CONFLICT")
        self.assertEqual(mutating_calls(self.docker.calls[len(before):]), [])

        auth = self.docker.find_container("mega2-auth-alpha")
        auth["Mounts"] = []
        self.docker.volumes.clear()
        before = list(self.docker.calls)
        with self.assertRaises(manifest.AuthorityError) as caught_mount:
            manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(caught_mount.exception.code, "AUTHORITY_CONFLICT")
        self.assertEqual(mutating_calls(self.docker.calls[len(before):]), [])
        self.assertNotIn("mega2-auth-alpha", self.docker.volumes)

    def test_dl58_repair_flock_released_when_lock_release_fails(self):
        self.ready_v1()
        original = manifest.release_lock

        def boom(handle, docker):
            raise manifest.AuthorityError("LOCK_IDENTITY_MISMATCH", "injected release failure")

        manifest.release_lock = boom
        self.addCleanup(lambda: setattr(manifest, "release_lock", original))
        with self.assertRaises(manifest.AuthorityError):
            manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        manifest.release_lock = original
        lock_path = self.root / ".lock"
        fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)

    def test_dl58_status_project_mismatch_unlock_pid_help_and_missing_docker(self):
        image_id = hexid("img-status")
        pinned = {"mega2": {"image_ref": "example/mega2:latest", "image_id": image_id, "digest": "sha256:" + hexid("st")}}
        doc = self.write_manifest(pinned=pinned)
        self.docker.pin_image("beta", "mega2", image_id)
        self.docker.add_project_container("beta", "mega2", image_id)
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.deployment_status(doc, docker=self.docker, project="beta", authority_root=self.root)
        self.assertEqual(caught.exception.code, "AUTHORITY_CONFLICT")
        self.assertFalse(any(call and call[0] in ("ps", "inspect") for call in self.docker.calls))

        token = "a" * 64
        labels = {
            "com.mega2.lock_token": token,
            "com.mega2.owner_host_id": "host-a",
            "com.mega2.owner_boot_id": "boot-1",
            "com.mega2.owner_pid": "0",
            "com.mega2.owner_pid_starttime": "111",
            "com.mega2.authority_root": str(self.root),
        }
        lock_id = self.docker.add_container("mega2-lock-alpha", labels=labels)
        with self.assertRaises(manifest.AuthorityError) as caught_pid:
            manifest.authority_unlock(
                self.root, lock_id, token, self.docker, project="alpha",
                owner={"host_id": "host-a", "boot_id": "boot-1"},
            )
        self.assertEqual(caught_pid.exception.code, "LOCK_IDENTITY_MISMATCH")
        self.assertIn(lock_id, self.docker.containers)

        self.assertEqual(manifest.cli(["status", "--help"]), 0)
        self.assertEqual(manifest.cli(["authority", "repair", "--help"]), 0)

        class MissingDocker:
            def run(self, *args):
                raise FileNotFoundError("docker")

        with self.assertRaises(manifest.AuthorityError) as caught_docker:
            manifest.list_project_containers(MissingDocker(), "alpha")
        self.assertEqual(caught_docker.exception.code, "DAEMON_UNREACHABLE")
        with self.assertRaises(manifest.AuthorityError) as caught_scan:
            manifest.residual_fence_state(self.root, "deploy", docker=MissingDocker(), project="alpha")
        self.assertEqual(caught_scan.exception.code, "DAEMON_UNREACHABLE")

    def test_dl58_fence_ownership_and_repair_identity_mutants(self):
        self.ready_v1()
        cid = self.stamp_service(self.docker.add_container("alpha-mega2-1", running=False), "mega2")
        for field, value in (("op", "backup"), ("project", "beta"), ("authority_root", "/elsewhere")):
            fence = {
                "op": "update",
                "project": "alpha",
                "authority_root": str(self.root),
                "tx_id": "tx1",
                "services": {"mega2": service_snapshot("mega2", cid)},
            }
            fence[field] = value
            (self.root / "update-fence-state.json").write_text(json.dumps(fence), encoding="utf-8")
            self.assertTrue(manifest.residual_fence_state(self.root, "update", docker=self.docker, project="alpha"))
            (self.root / "update-fence-state.json").unlink()
        stopped = self.stamp_service(self.docker.add_container("alpha-mega2-stopped", running=True), "mega2")
        self._owned_fence(stopped, services={"mega2": service_snapshot("mega2", stopped, was_running=False)})
        with self.assertRaises(manifest.AuthorityError):
            manifest.resume_fence_reentry(self.root, "update", self.docker, "alpha")
        self.assertTrue(self.docker.containers[stopped]["State"]["Running"])
        (self.root / "update-fence-state.json").unlink()
        missing = "c" * 64
        self._owned_fence(missing)
        with self.assertRaises(manifest.AuthorityError) as caught_missing:
            manifest.resume_fence_reentry(self.root, "update", self.docker, "alpha")
        self.assertEqual(caught_missing.exception.code, "AUTHORITY_CONFLICT")
        (self.root / "update-fence-state.json").unlink()
        retry_cid = self.stamp_service(self.docker.add_container("alpha-mega2-retry", running=False), "mega2")
        self._owned_fence(
            retry_cid,
            services={"mega2": service_snapshot("mega2", retry_cid, restart_policy="on-failure", max_retry_count=4)},
        )
        manifest.resume_fence_reentry(self.root, "update", self.docker, "alpha")
        self.assertEqual(
            self.docker.containers[retry_cid]["HostConfig"]["RestartPolicy"]["MaximumRetryCount"],
            4,
        )
        other = "mega2-rollback/beta/mega2:tx"
        self.docker.images[other] = {"Id": self.docker.next_id(), "RepoTags": [other], "RepoDigests": []}
        self.assertEqual(manifest.residual_fence_state(self.root, "deploy", docker=self.docker, project="alpha"), [])
        host = self.local_auth / "alpha" / ".mega2-authority.json"
        payload = json.loads(host.read_text(encoding="utf-8"))
        payload["deployment_id"] = "dep-other"
        host.write_text(json.dumps(payload), encoding="utf-8")
        os.chmod(host, 0o600)
        with self.assertRaises(manifest.AuthorityError) as caught_id:
            manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(caught_id.exception.code, "AUTHORITY_CONFLICT")
        payload["deployment_id"] = "dep-1"
        payload["pin_volume"] = "mega2-auth-other"
        host.write_text(json.dumps(payload), encoding="utf-8")
        os.chmod(host, 0o600)
        with self.assertRaises(manifest.AuthorityError) as caught_pin:
            manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(caught_pin.exception.code, "AUTHORITY_CONFLICT")

    def test_dl58_denied_repair_and_session_do_not_chmod_or_reconcile(self):
        self.ready_v1()
        os.chmod(self.root, 0o750)
        (self.root / "backup-fence-state.json").write_text("{}", encoding="utf-8")
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(caught.exception.code, "RESIDUAL_FENCE_STATE")
        self.assertEqual(stat.S_IMODE(self.root.stat().st_mode), 0o750)
        pending = manifest.pending_sync_path(manifest.manifest_path(self.root))
        pending.write_text("pending\n", encoding="utf-8")
        with self.assertRaises(manifest.AuthorityError) as caught_session:
            with manifest.WriteAuthoritySession(
                "deploy", "alpha", docker=self.docker, authority_root=self.root, anchor_image="nginx:stable-alpine"
            ):
                self.fail("foreign fence must deny before reconcile")
        self.assertEqual(caught_session.exception.code, "RESIDUAL_FENCE_STATE")
        self.assertTrue(pending.exists())
        self.assertEqual(stat.S_IMODE(self.root.stat().st_mode), 0o750)
        os.chmod(self.root, 0o700)


    def test_dl58_wrong_phase_db_restore_and_string_flags_stay_intact(self):
        cid = self.stamp_service(self.docker.add_container("alpha-mega2-1", running=False), "mega2")
        self.docker.containers[cid]["HostConfig"]["RestartPolicy"]["Name"] = "no"
        path = self.root / "update-fence-state.json"
        for extra in (
            {"phase": "stage_a_clone", "db_restore_required": True},
            {"phase": "backup_ready", "db_restore_required": True},
            {"phase": "prepared", "stop_barrier_started": True, "db_restore_required": True},
            {"stop_barrier_started": "true"},
            {"db_restore_required": True},
        ):
            with self.subTest(extra=extra):
                fence = {
                    "op": "update",
                    "project": "alpha",
                    "authority_root": str(self.root),
                    "services": {"mega2": service_snapshot("mega2", cid)},
                }
                fence.update(extra)
                path.write_text(json.dumps(fence), encoding="utf-8")
                before = list(self.docker.calls)
                with self.assertRaises(manifest.AuthorityError) as caught:
                    manifest.resume_fence_reentry(self.root, "update", self.docker, "alpha", db_restore=lambda root: None)
                self.assertIn(caught.exception.code, ("RESIDUAL_FENCE_STATE", "MANIFEST_CORRUPT"))
                self.assertTrue(path.exists())
                self.assertEqual(self.docker.containers[cid]["HostConfig"]["RestartPolicy"]["Name"], "no")
                self.assertFalse(any(call and call[0] in ("update", "start") for call in self.docker.calls[len(before):]))

    def test_dl58_public_cli_repair_unlock_status_and_bad_evidence(self):
        self.ready_v1()
        previous = manifest.DockerClient
        manifest.DockerClient = lambda: self.docker
        self.addCleanup(lambda: setattr(manifest, "DockerClient", previous))
        image_id = hexid("img-public-status")
        pinned = {"mega2": {"image_ref": "example/mega2:latest", "image_id": image_id, "digest": "sha256:" + hexid("pub")}}
        doc = manifest.load_manifest(manifest.manifest_path(self.root))
        doc["pinned_images"] = pinned
        manifest.sync_manifest_durable(
            manifest.manifest_path(self.root), doc, fsync_parent=lambda path: None
        )
        self.docker.pin_image("alpha", "mega2", image_id)
        self.docker.add_project_container("alpha", "mega2", image_id)
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = app.main(["cli", "status", "--authority-root", str(self.root), "--project", "alpha", "--json"])
        self.assertEqual(rc, 0, err.getvalue() + out.getvalue())
        report = json.loads(out.getvalue())
        self.assertEqual(report["overall"], "in_sync")
        self.assertEqual(report["services"]["mega2"]["classification"], "in_sync")
        repair_out = io.StringIO()
        repair_err = io.StringIO()
        with redirect_stdout(repair_out), redirect_stderr(repair_err):
            rc = app.main(["cli", "authority", "repair", "--authority-root", str(self.root), "--project", "alpha"])
        self.assertEqual(rc, 0, repair_out.getvalue() + repair_err.getvalue())
        self.assertIn("repaired", repair_out.getvalue())
        token = "a" * 64
        labels = {
            "com.mega2.lock_token": token,
            "com.mega2.owner_host_id": "host-a",
            "com.mega2.owner_boot_id": "boot-1",
            "com.mega2.owner_pid": "555",
            "com.mega2.owner_pid_starttime": "111",
            "com.mega2.authority_root": str(self.root),
        }
        lock_id = self.docker.add_container("mega2-lock-alpha", labels=labels)
        unlock_out = io.StringIO()
        with redirect_stdout(unlock_out):
            rc = manifest.authority_unlock(
                self.root, lock_id, token, self.docker, project="alpha",
                owner={"host_id": "host-a", "boot_id": "boot-1"},
                process_probe=lambda pid: (False, None),
            )
        self.assertEqual(rc["released"], lock_id)
        remote = FakeDocker()
        remote_lock = remote.add_container("mega2-lock-alpha", labels=dict(labels, **{"com.mega2.owner_host_id": "other", "com.mega2.owner_boot_id": "boot-2"}))
        released_remote = manifest.authority_unlock(
            self.root, remote_lock, token, remote, project="alpha",
            owner={"host_id": "host-a", "boot_id": "boot-1"},
            process_probe=lambda pid: (True, "111"),
        )
        self.assertEqual(released_remote["released"], remote_lock)
        self.assertNotIn(remote_lock, remote.containers)
        state = self.base / "deploy-state.json"
        state.write_text("{", encoding="utf-8")
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.load_config_refs(self.root)
        self.assertEqual(caught.exception.code, "AUTHORITY_CONFLICT")
        host = self.base / "host-auth.json"
        host.write_text("[]\n", encoding="utf-8")
        os.chmod(host, 0o600)
        with self.assertRaises(manifest.AuthorityError) as caught_list:
            manifest.verify_local_authority_record("dep", "alpha", str(self.root))
        self.assertEqual(caught_list.exception.code, "AUTHORITY_CONFLICT")

    def _patch_docker(self, docker=None):
        previous = manifest.DockerClient
        target = self.docker if docker is None else docker
        manifest.DockerClient = lambda *args, **kwargs: target
        self.addCleanup(lambda: setattr(manifest, "DockerClient", previous))

    def _rewrite_manifest(self, **fields):
        path = manifest.manifest_path(self.root)
        doc = manifest.load_manifest(path)
        doc.update(fields)
        return manifest.sync_manifest_durable(path, doc, fsync_parent=lambda parent: None)

    def test_dl58_saved_state_wipe_without_secrets_dir_still_probes(self):
        deploy_b = self.base / "wipe-b"
        deploy_b.mkdir()
        (deploy_b / "deploy-state.json").write_text(
            json.dumps({
                "schema_version": 1,
                "values": {
                    "deployment.project_name": "alpha",
                    "deployment.mode": "storage-only",
                    "deployment.deploy_dir": str(deploy_b),
                },
            }),
            encoding="utf-8",
        )
        self.assertFalse((deploy_b / "secrets" / "alpha").exists())
        foreign_root = self.base / "root-a" / "secrets" / "alpha"
        labels = manifest.expected_labels("alpha", "dep-a", str(foreign_root))
        self.docker.volumes["mega2-auth-alpha"] = {
            "Name": "mega2-auth-alpha",
            "Labels": labels,
            "Content": "foreign",
        }
        self.docker.add_container(
            "mega2-auth-alpha",
            labels=labels,
            mounts=[{"Type": "volume", "Name": "mega2-auth-alpha", "RW": False}],
        )
        orphan = "mega2-candidate/alpha/mega2:orphan"
        self.docker.images[orphan] = {"Id": self.docker.next_id(), "RepoTags": [orphan], "RepoDigests": []}
        runner_calls = []

        def runner(command, **kwargs):
            runner_calls.append(command)
            raise AssertionError("wipe runner must stay empty")

        self._patch_docker()
        err = io.StringIO()
        rc = app.cli_main(
            ["wipe", "--confirm-wipe", "--yes", "--non-interactive"],
            environ={
                "HOME": str(self.base),
                "MEGA2_DEPLOY_DIR": str(deploy_b),
                "MEGA2_LOCAL_AUTHORITY_DIR": str(self.local_auth),
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            },
            stderr=err,
            stdout=io.StringIO(),
            wipe_runner=runner,
        )
        self.assertNotEqual(rc, 0, err.getvalue())
        self.assertEqual(runner_calls, [])
        self.assertTrue(self.docker.calls)
        self.assertIn("mega2-auth-alpha", self.docker.volumes)
        self.assertEqual(self.docker.volumes["mega2-auth-alpha"]["Content"], "foreign")
        self.assertIn(orphan, self.docker.images)
        self.assertFalse((deploy_b / "secrets" / "alpha").exists())

    def test_dl58_session_admission_denial_keeps_owned_fence(self):
        self.ready_v1()
        self._rewrite_manifest(challenge_state="cutover-frozen")
        cid = self.stamp_service(self.docker.add_container("alpha-mega2-1", running=False), "mega2")
        self.docker.containers[cid]["HostConfig"]["RestartPolicy"]["Name"] = "no"
        self._owned_fence(cid)
        before = list(self.docker.calls)
        with self.assertRaises(manifest.AuthorityError) as caught:
            with manifest.WriteAuthoritySession(
                "update", "alpha", docker=self.docker, authority_root=self.root, anchor_image="nginx:stable-alpine"
            ):
                self.fail("frozen admission must deny before recovery")
        self.assertIn(caught.exception.code, ("AUTHORITY_STATE_BLOCKED", "AUTHORITY_CONFLICT"))
        self.assertTrue((self.root / "update-fence-state.json").exists())
        self.assertEqual(self.docker.containers[cid]["HostConfig"]["RestartPolicy"]["Name"], "no")
        self.assertFalse(self.docker.containers[cid]["State"]["Running"])
        self.assertFalse(any(call and call[0] in ("update", "start") for call in self.docker.calls[len(before):]))
        self.assertEqual(self.lock_names(), [])

    def test_dl58_db_restore_refuses_live_writer_and_malformed_progress(self):
        self.write_manifest()
        cid = self.stamp_service(self.docker.add_container("alpha-mega2-1", running=True), "mega2")
        self.docker.containers[cid]["HostConfig"]["RestartPolicy"]["Name"] = "no"
        path = self.root / "update-fence-state.json"
        self._owned_fence(
            cid,
            phase="stage_b_mutating",
            db_restore_required=True,
            db_restore_started=False,
            db_restored=False,
        )
        calls = {"n": 0}

        def provider(root):
            calls["n"] += 1
            calls["running"] = self.docker.containers[cid]["State"]["Running"]

        with self.assertRaises(manifest.AuthorityError) as caught_live:
            manifest.resume_fence_reentry(self.root, "update", self.docker, "alpha", db_restore=provider)
        self.assertEqual(caught_live.exception.code, "AUTHORITY_CONFLICT")
        self.assertEqual(calls["n"], 0)
        self.assertTrue(path.exists())
        self.assertTrue(self.docker.containers[cid]["State"]["Running"])
        self.assertEqual(self.docker.containers[cid]["HostConfig"]["RestartPolicy"]["Name"], "no")

        self.docker.containers[cid]["State"]["Running"] = False
        fence = json.loads(path.read_text(encoding="utf-8"))
        fence["db_restore_started"] = "true"
        path.write_text(json.dumps(fence), encoding="utf-8")
        with self.assertRaises(manifest.AuthorityError) as caught_flag:
            manifest.resume_fence_reentry(self.root, "update", self.docker, "alpha", db_restore=provider)
        self.assertEqual(caught_flag.exception.code, "MANIFEST_CORRUPT")
        self.assertEqual(calls["n"], 0)
        self.assertTrue(path.exists())
        self.assertFalse(self.docker.containers[cid]["State"]["Running"])

        fence["db_restore_started"] = False
        fence["db_restored"] = True
        path.write_text(json.dumps(fence), encoding="utf-8")
        with self.assertRaises(manifest.AuthorityError) as caught_order:
            manifest.resume_fence_reentry(self.root, "update", self.docker, "alpha", db_restore=provider)
        self.assertEqual(caught_order.exception.code, "MANIFEST_CORRUPT")
        self.assertEqual(calls["n"], 0)
        self.assertTrue(path.exists())

    def test_dl58_crash_after_start_and_partial_stop_reentry_converge(self):
        cid = self.stamp_service(self.docker.add_container("alpha-mega2-1", running=False), "mega2")
        self.docker.containers[cid]["HostConfig"]["RestartPolicy"]["Name"] = "no"
        self._owned_fence(cid)
        path = self.root / "update-fence-state.json"
        original_unlink = Path.unlink

        flaky_unlink_state = {"failed": False}

        def flaky_unlink(self_path, *args, **kwargs):
            if self_path == path and not flaky_unlink_state["failed"]:
                flaky_unlink_state["failed"] = True
                raise OSError("injected unlink failure")
            return original_unlink(self_path, *args, **kwargs)

        Path.unlink = flaky_unlink
        self.addCleanup(lambda: setattr(Path, "unlink", original_unlink))
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.resume_fence_reentry(self.root, "update", self.docker, "alpha")
        self.assertEqual(caught.exception.code, "RESIDUAL_FENCE_STATE")
        self.assertTrue(self.docker.containers[cid]["State"]["Running"])
        self.assertTrue(path.exists())
        result = manifest.resume_fence_reentry(self.root, "update", self.docker, "alpha")
        self.assertTrue(result["barrier_lifted"])
        self.assertFalse(path.exists())
        self.assertEqual(self.docker.containers[cid]["HostConfig"]["RestartPolicy"]["Name"], "unless-stopped")
        self.assertTrue(self.docker.containers[cid]["State"]["Running"])

        mega = self.stamp_service(self.docker.add_container("alpha-mega2-partial", running=False), "mega2")
        web = self.stamp_service(self.docker.add_container("alpha-web-partial", running=True), "web")
        self.docker.containers[mega]["HostConfig"]["RestartPolicy"]["Name"] = "no"
        self.docker.containers[web]["HostConfig"]["RestartPolicy"]["Name"] = "no"
        self._owned_fence(
            mega,
            phase="stop_barrier_started",
            stop_barrier_started=True,
            services={
                "mega2": service_snapshot("mega2", mega),
                "web": service_snapshot("web", web),
            },
        )
        partial = manifest.resume_fence_reentry(self.root, "update", self.docker, "alpha")
        self.assertEqual(sorted(partial["restored"]), ["mega2", "web"])
        self.assertTrue(partial["barrier_lifted"])
        self.assertTrue(self.docker.containers[mega]["State"]["Running"])
        self.assertTrue(self.docker.containers[web]["State"]["Running"])
        self.assertEqual(self.docker.containers[web]["HostConfig"]["RestartPolicy"]["Name"], "unless-stopped")
        self.assertFalse((self.root / "update-fence-state.json").exists())

        first = self.stamp_service(self.docker.add_container("alpha-mega2-mid", running=False), "mega2")
        second = self.stamp_service(self.docker.add_container("alpha-web-mid", running=False), "web")
        self.docker.containers[first]["HostConfig"]["RestartPolicy"]["Name"] = "no"
        self.docker.containers[second]["HostConfig"]["RestartPolicy"]["Name"] = "no"
        self._owned_fence(
            first,
            services={
                "mega2": service_snapshot("mega2", first),
                "web": service_snapshot("web", second),
            },
        )
        armed = {"fail": True}

        def fail_second(args):
            return args and args[0] == "update" and args[-1] == second and armed["fail"]

        self.docker.responses.append((fail_second, (1, "", "injected update failure")))
        with self.assertRaises(manifest.AuthorityError):
            manifest.resume_fence_reentry(self.root, "update", self.docker, "alpha")
        self.assertTrue(self.docker.containers[first]["State"]["Running"])
        self.assertFalse(self.docker.containers[second]["State"]["Running"])
        self.assertTrue((self.root / "update-fence-state.json").exists())
        armed["fail"] = False
        finished = manifest.resume_fence_reentry(self.root, "update", self.docker, "alpha")
        self.assertTrue(finished["barrier_lifted"])
        self.assertTrue(self.docker.containers[second]["State"]["Running"])
        self.assertFalse((self.root / "update-fence-state.json").exists())

    def test_dl58_reconcile_refuses_residual_fence_and_orphan_tag(self):
        self.ready_v1()
        self._patch_docker()
        pending = manifest.pending_sync_path(manifest.manifest_path(self.root))
        pending.write_text("pending\n", encoding="utf-8")
        (self.root / "backup-fence-state.json").write_text("{}", encoding="utf-8")
        out = io.StringIO()
        with redirect_stdout(out):
            rc = manifest.cli(["reconcile", "--authority-root", str(self.root), "--project", "alpha"])
        self.assertEqual(rc, 3)
        self.assertEqual(json.loads(out.getvalue())["error"]["code"], "RESIDUAL_FENCE_STATE")
        self.assertTrue(pending.exists())
        self.assertEqual(self.lock_names(), [])
        self.assertFalse((self.root / ".lock").exists())
        (self.root / "backup-fence-state.json").unlink()
        orphan = "mega2-candidate/alpha/mega2:orphan"
        self.docker.images[orphan] = {"Id": self.docker.next_id(), "RepoTags": [orphan], "RepoDigests": []}
        out = io.StringIO()
        with redirect_stdout(out):
            rc = manifest.cli(["reconcile", "--authority-root", str(self.root), "--project", "alpha"])
        self.assertEqual(rc, 3)
        self.assertEqual(json.loads(out.getvalue())["error"]["code"], "RESIDUAL_FENCE_STATE")
        self.assertTrue(pending.exists())
        self.assertIn(orphan, self.docker.images)
        self.docker.images.pop(orphan)
        out = io.StringIO()
        with redirect_stdout(out):
            rc = manifest.cli(["reconcile", "--authority-root", str(self.root), "--project", "alpha"])
        self.assertEqual(rc, 0, out.getvalue())
        self.assertTrue(json.loads(out.getvalue())["reconciled"])
        self.assertFalse(pending.exists())
        self.assertEqual(self.lock_names(), [])

    def test_dl58_lock_loss_stops_start_and_artifact_retirement(self):
        self.ready_v1()
        cid = self.stamp_service(self.docker.add_container("alpha-mega2-1", running=False), "mega2")
        self.docker.containers[cid]["HostConfig"]["RestartPolicy"]["Name"] = "no"
        tag = "mega2-rollback/alpha/mega2:tx1"
        self.docker.images[tag] = {"Id": self.docker.next_id(), "RepoTags": [tag], "RepoDigests": []}
        (self.root / "rollback-compose-tx1.yml").write_text("services: {}\n", encoding="utf-8")
        self._owned_fence(cid, services={"mega2": service_snapshot("mega2", cid, rollback_tag=tag)})
        original = self.docker.run
        dropped = {"after": None}

        def drop_lock_after(kind):
            def wrapped(*args):
                result = original(*args)
                if args and args[0] == kind and dropped["after"] is None:
                    dropped["after"] = kind
                    for lock_id, container in list(self.docker.containers.items()):
                        if "mega2-lock-" in container["Name"]:
                            self.docker.containers.pop(lock_id)
                return result
            return wrapped

        self.docker.run = drop_lock_after("update")
        with self.assertRaises(manifest.AuthorityError) as caught_start:
            with manifest.WriteAuthoritySession(
                "update", "alpha", docker=self.docker, authority_root=self.root, anchor_image="nginx:stable-alpine"
            ):
                self.fail("lock loss must stop recovery")
        self.assertEqual(caught_start.exception.code, "LOCK_IDENTITY_MISMATCH")
        self.assertFalse(self.docker.containers[cid]["State"]["Running"])
        self.assertTrue((self.root / "update-fence-state.json").exists())
        self.assertTrue((self.root / "rollback-compose-tx1.yml").exists())
        self.assertIn(tag, self.docker.images)

        self.docker.containers[cid]["State"]["Running"] = False
        self.docker.containers[cid]["HostConfig"]["RestartPolicy"]["Name"] = "no"
        dropped["after"] = None
        self.docker.run = drop_lock_after("start")
        with self.assertRaises(manifest.AuthorityError) as caught_retire:
            with manifest.WriteAuthoritySession(
                "update", "alpha", docker=self.docker, authority_root=self.root, anchor_image="nginx:stable-alpine"
            ):
                self.fail("lock loss must stop artifact retirement")
        self.assertEqual(caught_retire.exception.code, "LOCK_IDENTITY_MISMATCH")
        self.assertTrue((self.root / "update-fence-state.json").exists())
        self.assertTrue((self.root / "rollback-compose-tx1.yml").exists())
        self.assertIn(tag, self.docker.images)

    def test_dl58_repair_conflict_branches_and_symlink_root(self):
        self.ready_v1()
        marker = self.root / ".mega2-owner-pgdata-testhash.json"
        marker.write_text(
            json.dumps({
                "project": "beta",
                "authority_root": str(self.root),
                "deployment_id": "dep-1",
            }),
            encoding="utf-8",
        )
        os.chmod(marker, 0o600)
        before = list(self.docker.calls)
        with self.assertRaises(manifest.AuthorityError) as caught_project:
            manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(caught_project.exception.code, "AUTHORITY_CONFLICT")
        self.assertEqual(mutating_calls(self.docker.calls[len(before):]), [])
        marker.write_text(
            json.dumps({
                "project": "alpha",
                "authority_root": "/elsewhere",
                "deployment_id": "dep-1",
            }),
            encoding="utf-8",
        )
        with self.assertRaises(manifest.AuthorityError) as caught_root:
            manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(caught_root.exception.code, "AUTHORITY_CONFLICT")
        marker.write_text(
            json.dumps({
                "project": "alpha",
                "authority_root": str(self.root),
                "deployment_id": "dep-other",
            }),
            encoding="utf-8",
        )
        with self.assertRaises(manifest.AuthorityError) as caught_id:
            manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(caught_id.exception.code, "AUTHORITY_CONFLICT")
        marker.unlink()

        bind = self.base / "pgdata"
        bind.mkdir()
        digest = hashlib.sha256(str(bind.resolve()).encode("utf-8")).hexdigest()[:12]
        (self.root / ".mega2-scope.json").write_text(
            json.dumps({
                "authority_schema": 1,
                "project": "alpha",
                "authority_root": str(self.root),
                "deployment_id": "dep-1",
                "binds": [{"role": "pgdata", "realpath": str(bind.resolve())}],
            }),
            encoding="utf-8",
        )
        with self.assertRaises(manifest.AuthorityError) as caught_missing:
            manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(caught_missing.exception.code, "AUTHORITY_CONFLICT")
        owner = bind.parent / f".mega2-owner-pgdata-{digest}.json"
        owner.write_text(
            json.dumps({
                "project": "beta",
                "authority_root": str(self.root),
                "deployment_id": "dep-1",
            }),
            encoding="utf-8",
        )
        os.chmod(owner, 0o600)
        with self.assertRaises(manifest.AuthorityError) as caught_bind:
            manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(caught_bind.exception.code, "AUTHORITY_CONFLICT")
        owner.unlink()
        (self.root / ".mega2-scope.json").unlink()

        path = manifest.manifest_path(self.root)
        raw = json.loads(path.read_text(encoding="utf-8"))
        raw["authority_root"] = "/elsewhere"
        path.write_text(json.dumps(raw), encoding="utf-8")
        with self.assertRaises(manifest.AuthorityError) as caught_manifest:
            manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(caught_manifest.exception.code, "AUTHORITY_CONFLICT")
        raw["authority_root"] = str(self.root)
        path.write_text(json.dumps(raw), encoding="utf-8")

        auth = self.docker.find_container("mega2-auth-alpha")
        self.docker.containers.pop(auth["Id"])
        physical_marker = self.root / ".mega2-owner-pgdata-symlink.json"
        physical_marker.write_text(
            json.dumps({
                "project": "alpha",
                "authority_root": str(self.root.resolve()),
                "deployment_id": "dep-1",
            }),
            encoding="utf-8",
        )
        os.chmod(physical_marker, 0o600)
        link = self.base / "secrets-link"
        os.symlink(str(self.root), str(link))
        result = manifest.authority_repair(link, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(result["repaired"], ["container"])
        self.assertEqual(self.lock_names(), [])
        self.assertIsNotNone(self.docker.find_container("mega2-auth-alpha"))

    def test_dl58_cli_unlock_status_exit_and_session_db_restore(self):
        self.ready_v1()
        self._patch_docker()
        image_id = hexid("img-cli-exit")
        self._rewrite_manifest(pinned_images={
            "mega2": {"image_ref": "example/mega2:latest", "image_id": image_id, "digest": "sha256:" + hexid("exit")}
        })
        self.docker.pin_image("alpha", "mega2", image_id)
        live = self.docker.add_project_container("alpha", "mega2", image_id)
        (self.base / "deploy-state.json").write_text(
            json.dumps({"values": {"images.mega2": "example/mega2:other"}}),
            encoding="utf-8",
        )
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = app.main(["cli", "status", "--authority-root", str(self.root), "--project", "alpha", "--json"])
        self.assertEqual(rc, 3, err.getvalue() + out.getvalue())
        self.assertEqual(json.loads(out.getvalue())["services"]["mega2"]["classification"], "config_ref_drift")
        (self.base / "deploy-state.json").unlink()
        self.docker.containers[live]["Image"] = hexid("img-other")
        out = io.StringIO()
        with redirect_stdout(out):
            rc = manifest.cli(["status", "--authority-root", str(self.root), "--project", "alpha", "--json"])
        self.assertEqual(rc, 3)
        self.assertEqual(json.loads(out.getvalue())["overall"], "drift")

        owner = manifest.host_identity()
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        proc.terminate()
        proc.wait(timeout=5)
        token = "d" * 64
        labels = {
            "com.mega2.lock_token": token,
            "com.mega2.owner_host_id": owner["host_id"],
            "com.mega2.owner_boot_id": owner["boot_id"],
            "com.mega2.owner_pid": str(proc.pid),
            "com.mega2.owner_pid_starttime": "1",
            "com.mega2.authority_root": str(self.root),
        }
        if owner.get("machine_id"):
            labels["com.mega2.owner_machine_id"] = owner["machine_id"]
        lock_id = self.docker.add_container("mega2-lock-alpha", labels=labels)
        refused = io.StringIO()
        with redirect_stdout(refused):
            bad_rc = manifest.cli([
                "authority", "unlock",
                "--authority-root", str(self.root),
                "--project", "other",
                "--lock-id", lock_id,
                "--lock-token", token,
            ])
        self.assertEqual(bad_rc, 3)
        self.assertIn(lock_id, self.docker.containers)
        unlocked = io.StringIO()
        with redirect_stdout(unlocked):
            ok_rc = manifest.cli([
                "authority", "unlock",
                "--authority-root", str(self.root),
                "--project", "alpha",
                "--lock-id", lock_id,
                "--lock-token", token,
            ])
        self.assertEqual(ok_rc, 0, unlocked.getvalue())
        self.assertEqual(json.loads(unlocked.getvalue())["released"], lock_id)
        self.assertNotIn(lock_id, self.docker.containers)

        cid = self.stamp_service(self.docker.add_container("alpha-mega2-db", running=False), "mega2")
        self.docker.containers[cid]["HostConfig"]["RestartPolicy"]["Name"] = "no"
        self._owned_fence(
            cid,
            phase="stage_b_mutating",
            db_restore_required=True,
            db_restore_started=False,
            db_restored=False,
        )
        calls = {"n": 0}

        def provider(root):
            calls["n"] += 1
            self.assertFalse(self.docker.containers[cid]["State"]["Running"])

        with manifest.WriteAuthoritySession(
            "update",
            "alpha",
            docker=self.docker,
            authority_root=self.root,
            anchor_image="nginx:stable-alpine",
            db_restore=provider,
        ):
            self.assertEqual(calls["n"], 1)
            self.assertFalse((self.root / "update-fence-state.json").exists())
        self.assertEqual(calls["n"], 1)
        self.assertTrue(self.docker.containers[cid]["State"]["Running"])

    def test_dl58_bundled_status_json_reaches_status(self):
        image_id = hexid("img-bundled-status")
        pinned = {"mega2": {"image_ref": "example/mega2:latest", "image_id": image_id, "digest": "sha256:" + hexid("bundle")}}
        self.write_manifest(pinned=pinned)
        cid = self.docker.add_project_container("alpha", "mega2", image_id)
        self.docker.pin_image("alpha", "mega2", image_id)
        fixture = {
            "containers": {
                cid: self.docker.containers[cid],
            },
            "images": {
                image_id: {"Id": image_id, "RepoTags": [], "RepoDigests": []},
                "mega2-active/alpha/mega2:current": {
                    "Id": image_id,
                    "RepoTags": ["mega2-active/alpha/mega2:current"],
                    "RepoDigests": [],
                },
            },
            "project": "alpha",
        }
        fixture_path = self.base / "docker-fixture.json"
        fixture_path.write_text(json.dumps(fixture), encoding="utf-8")
        bindir = self.base / "bin"
        bindir.mkdir()
        shim = bindir / "docker"
        shim.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "fix = json.loads(Path(os.environ['DL58_DOCKER_FIXTURE']).read_text())\n"
            "args = sys.argv[1:]\n"
            "if args[:1] == ['version']:\n"
            "    sys.stdout.write('29.0.0\\n'); raise SystemExit(0)\n"
            "if args[:1] == ['ps']:\n"
            "    wanted = None\n"
            "    for item in args:\n"
            "        if item.startswith('label=com.docker.compose.project='):\n"
            "            wanted = item.split('=', 2)[2]\n"
            "    ids = []\n"
            "    for cid, container in fix['containers'].items():\n"
            "        labels = container.get('Config', {}).get('Labels', {})\n"
            "        if wanted is None or labels.get('com.docker.compose.project') == wanted:\n"
            "            ids.append(cid)\n"
            "    sys.stdout.write('\\n'.join(ids) + ('\\n' if ids else ''))\n"
            "    raise SystemExit(0)\n"
            "if args[:1] == ['inspect']:\n"
            "    ref = args[-1]\n"
            "    container = fix['containers'].get(ref)\n"
            "    if container is None:\n"
            "        sys.stderr.write('Error: No such container: ' + ref + '\\n'); raise SystemExit(1)\n"
            "    sys.stdout.write(json.dumps([container])); raise SystemExit(0)\n"
            "if args[:2] == ['image', 'inspect']:\n"
            "    ref = args[2]\n"
            "    image = fix['images'].get(ref)\n"
            "    if image is None:\n"
            "        for item in fix['images'].values():\n"
            "            if item.get('Id') == ref or ref in item.get('RepoTags', []):\n"
            "                image = item\n"
            "                break\n"
            "    if image is None:\n"
            "        sys.stderr.write('Error: No such image: ' + ref + '\\n'); raise SystemExit(1)\n"
            "    sys.stdout.write(json.dumps([image])); raise SystemExit(0)\n"
            "sys.stderr.write('unexpected docker argv: ' + ' '.join(args) + '\\n')\n"
            "raise SystemExit(1)\n",
            encoding="utf-8",
        )
        os.chmod(shim, 0o755)
        env = {
            "HOME": str(self.base),
            "TMPDIR": str(self.base),
            "MEGA2_DEPLOY_DIR": str(self.base),
            "MEGA2_PROJECT": "alpha",
            "MEGA2_LOCAL_AUTHORITY_DIR": str(self.local_auth),
            "DL58_DOCKER_FIXTURE": str(fixture_path),
            "PATH": str(bindir) + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"),
            "DOCKER_CONFIG": os.environ.get("DOCKER_CONFIG", str(Path.home() / ".docker")),
        }
        bundled = subprocess.run(
            ["bash", str(CARD / "deploy-local.sh"), "status", "--project", "alpha", "--json"],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(bundled.returncode, 0, bundled.stderr + bundled.stdout)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", bundled.stdout + bundled.stderr)
        report = json.loads(bundled.stdout)
        self.assertEqual(report["overall"], "in_sync")
        self.assertEqual(report["services"]["mega2"]["classification"], "in_sync")
        drifted = json.loads(fixture_path.read_text(encoding="utf-8"))
        drifted["containers"][cid]["Image"] = hexid("img-bundled-drift")
        fixture_path.write_text(json.dumps(drifted), encoding="utf-8")
        drifted_run = subprocess.run(
            ["bash", str(CARD / "deploy-local.sh"), "status", "--json"],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(drifted_run.returncode, 3, drifted_run.stderr + drifted_run.stdout)
        drift_report = json.loads(drifted_run.stdout)
        self.assertEqual(drift_report["overall"], "drift")
        self.assertEqual(drift_report["services"]["mega2"]["classification"], "image_id_drift")

    def test_dl58_fence_deployment_and_generation_must_match_manifest(self):
        self.ready_v1()
        cid = self.stamp_service(self.docker.add_container("alpha-mega2-1", running=False), "mega2")
        self.docker.containers[cid]["HostConfig"]["RestartPolicy"]["Name"] = "no"
        self._owned_fence(
            cid,
            deployment_id="dep-other",
            generation=99,
            phase="stage_b_mutating",
            db_restore_required=True,
            db_restore_started=False,
            db_restored=False,
        )
        calls = {"n": 0}

        def provider(root):
            calls["n"] += 1

        before = list(self.docker.calls)
        with self.assertRaises(manifest.AuthorityError) as caught:
            with manifest.WriteAuthoritySession(
                "update",
                "alpha",
                docker=self.docker,
                authority_root=self.root,
                anchor_image="nginx:stable-alpine",
                db_restore=provider,
            ):
                self.fail("a foreign deployment fence must not authorize restore")
        self.assertEqual(caught.exception.code, "AUTHORITY_CONFLICT")
        self.assertEqual(calls["n"], 0)
        self.assertTrue((self.root / "update-fence-state.json").exists())
        self.assertFalse(self.docker.containers[cid]["State"]["Running"])
        self.assertFalse(any(call and call[0] in ("update", "start") for call in self.docker.calls[len(before):]))
        self.assertEqual(self.lock_names(), [])

    def test_dl58_started_restore_keeps_fence_without_required_flag(self):
        cid = self.stamp_service(self.docker.add_container("alpha-mega2-1", running=False), "mega2")
        self.docker.containers[cid]["HostConfig"]["RestartPolicy"]["Name"] = "no"
        self._owned_fence(
            cid,
            phase="backup_ready",
            db_restore_started=True,
            db_restored=False,
            db_restore_required=False,
        )
        before = list(self.docker.calls)
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.resume_fence_reentry(self.root, "update", self.docker, "alpha")
        self.assertEqual(caught.exception.code, "DB_RESTORE_UNCERTAIN")
        self.assertTrue((self.root / "update-fence-state.json").exists())
        self.assertFalse(self.docker.containers[cid]["State"]["Running"])
        self.assertEqual(self.docker.containers[cid]["HostConfig"]["RestartPolicy"]["Name"], "no")
        self.assertFalse(any(call and call[0] in ("update", "start") for call in self.docker.calls[len(before):]))

    def test_dl58_db_restore_refuses_missing_running_evidence(self):
        self.write_manifest()
        cid = self.stamp_service(self.docker.add_container("alpha-mega2-1", running=True), "mega2")
        self.docker.containers[cid]["HostConfig"]["RestartPolicy"]["Name"] = "no"
        self.docker.containers[cid]["State"] = {}
        self._owned_fence(
            cid,
            phase="stage_b_mutating",
            db_restore_required=True,
            db_restore_started=False,
            db_restored=False,
        )
        calls = {"n": 0}

        def provider(root):
            calls["n"] += 1

        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.resume_fence_reentry(self.root, "update", self.docker, "alpha", db_restore=provider)
        self.assertEqual(caught.exception.code, "AUTHORITY_CONFLICT")
        self.assertEqual(calls["n"], 0)
        self.assertTrue((self.root / "update-fence-state.json").exists())
        self.assertEqual(self.docker.containers[cid]["State"], {})
        self.assertEqual(self.docker.containers[cid]["HostConfig"]["RestartPolicy"]["Name"], "no")

    def test_dl58_repair_lock_loss_blocks_start_and_removal(self):
        self.ready_v1()
        auth = self.docker.find_container("mega2-auth-alpha")
        auth["State"]["Running"] = False
        auth_id = auth["Id"]
        original = manifest.inspect_object

        def drop_before_start(docker, ref):
            result = original(docker, ref)
            if ref == auth_id and result is not None:
                lock = self.docker.find_container("mega2-lock-alpha")
                if lock is not None:
                    self.docker.containers.pop(lock["Id"], None)
            return result

        manifest.inspect_object = drop_before_start
        self.addCleanup(lambda: setattr(manifest, "inspect_object", original))
        before = list(self.docker.calls)
        with self.assertRaises(manifest.AuthorityError) as caught_start:
            manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(caught_start.exception.code, "LOCK_IDENTITY_MISMATCH")
        self.assertFalse(any(call and call[0] == "start" and call[-1] == auth_id for call in self.docker.calls[len(before):]))
        self.assertFalse(any(call and call[0] == "rm" and call[-1] == auth_id for call in self.docker.calls[len(before):]))
        self.assertIn(auth_id, self.docker.containers)

        manifest.inspect_object = original
        for lock_id, container in list(self.docker.containers.items()):
            if "mega2-lock-" in container["Name"]:
                self.docker.containers.pop(lock_id, None)
        auth = self.docker.find_container("mega2-auth-alpha")
        auth["State"]["Running"] = False
        auth_id = auth["Id"]
        seen = {"n": 0}

        def drop_before_remove(docker, ref):
            result = original(docker, ref)
            if ref == auth_id and result is not None:
                seen["n"] += 1
                if seen["n"] == 2:
                    result["State"]["Running"] = False
                    lock = self.docker.find_container("mega2-lock-alpha")
                    if lock is not None:
                        self.docker.containers.pop(lock["Id"], None)
            return result

        manifest.inspect_object = drop_before_remove
        before = list(self.docker.calls)
        with self.assertRaises(manifest.AuthorityError) as caught_rm:
            manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(caught_rm.exception.code, "LOCK_IDENTITY_MISMATCH")
        self.assertTrue(any(call and call[0] == "start" and call[-1] == auth_id for call in self.docker.calls[len(before):]))
        self.assertFalse(any(call and call[0] == "rm" and call[-1] == auth_id for call in self.docker.calls[len(before):]))
        self.assertIn(auth_id, self.docker.containers)

    def test_dl58_reconcile_release_failure_is_nonzero(self):
        self.ready_v1()
        self._patch_docker()
        pending = manifest.pending_sync_path(manifest.manifest_path(self.root))
        pending.write_text("pending\n", encoding="utf-8")
        original = manifest.release_lock

        def boom(handle, docker):
            raise manifest.AuthorityError("LOCK_IDENTITY_MISMATCH", "injected release failure")

        manifest.release_lock = boom
        self.addCleanup(lambda: setattr(manifest, "release_lock", original))
        out = io.StringIO()
        with redirect_stdout(out):
            rc = manifest.cli(["reconcile", "--authority-root", str(self.root), "--project", "alpha"])
        payload = json.loads(out.getvalue())
        self.assertEqual(rc, 3)
        self.assertTrue(payload["reconciled"])
        self.assertEqual(payload["error"]["code"], "LOCK_IDENTITY_MISMATCH")
        self.assertFalse(pending.exists())
        self.assertTrue(self.lock_names())
        lock_path = self.root / ".lock"
        fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)

    def test_dl58_status_one_shot_exit_codes(self):
        mega_id = hexid("img-mega2-oneshot")
        init_id = hexid("img-website-db-init")
        pinned = {
            "mega2": {"image_ref": "example/mega2:latest", "image_id": mega_id, "digest": "sha256:" + hexid("m")},
            "website-db-init": {
                "image_ref": "example/website-db-init:latest",
                "image_id": init_id,
                "digest": "sha256:" + hexid("w"),
            },
        }
        doc = self.write_manifest(pinned=pinned)
        self.docker.pin_image("alpha", "mega2", mega_id)
        self.docker.add_project_container("alpha", "mega2", mega_id)
        self.docker.pin_image("alpha", "website-db-init", init_id)
        init_cid = self.docker.add_project_container("alpha", "website-db-init", init_id, running=False)
        self.docker.containers[init_cid]["State"]["Status"] = "created"
        self.docker.containers[init_cid]["State"]["ExitCode"] = 0
        self.docker.containers[init_cid]["HostConfig"]["RestartPolicy"]["Name"] = "no"
        created = manifest.deployment_status(doc, docker=self.docker)
        self.assertEqual(created["services"]["website-db-init"]["classification"], "container_exited")
        self.assertEqual(created["overall"], "drift")
        self.docker.containers[init_cid]["State"]["Status"] = "exited"
        ok = manifest.deployment_status(doc, docker=self.docker)
        self.assertEqual(ok["services"]["mega2"]["classification"], "in_sync")
        self.assertEqual(ok["services"]["website-db-init"]["classification"], "in_sync")
        self.assertEqual(ok["overall"], "in_sync")
        self.docker.containers[init_cid]["State"]["ExitCode"] = 1
        failed = manifest.deployment_status(doc, docker=self.docker)
        self.assertEqual(failed["services"]["website-db-init"]["classification"], "container_exit_failed")
        self.assertEqual(failed["overall"], "drift")
        self._patch_docker()
        out = io.StringIO()
        with redirect_stdout(out):
            rc = manifest.cli(["status", "--authority-root", str(self.root), "--project", "alpha"])
        self.assertEqual(rc, 3)
        self.assertIn("website-db-init container_exit_failed", out.getvalue())

    def test_dl58_repair_and_reconcile_use_custom_deploy_images(self):
        self.ready_v1()
        auth = self.docker.find_container("mega2-auth-alpha")
        self.docker.containers.pop(auth["Id"])
        self.docker.images.pop("nginx:stable-alpine", None)
        custom = {
            "nginx": "mirror.example/nginx:1",
            "redis": "mirror.example/redis:1",
            "postgres": "mirror.example/postgres:1",
            "mega2": "mirror.example/mega2:1",
        }
        for ref in custom.values():
            self.docker.add_image(ref)
        (self.base / "deploy-state.json").write_text(
            json.dumps({"values": {"images." + role: ref for role, ref in custom.items()}}),
            encoding="utf-8",
        )
        self._patch_docker()
        out = io.StringIO()
        with redirect_stdout(out):
            rc = manifest.cli(["authority", "repair", "--authority-root", str(self.root), "--project", "alpha"])
        self.assertEqual(rc, 0, out.getvalue())
        rebuilt = self.docker.find_container("mega2-auth-alpha")
        self.assertIsNotNone(rebuilt)
        self.assertTrue(rebuilt["State"]["Running"])
        self.docker.containers.pop(rebuilt["Id"])
        pending = manifest.pending_sync_path(manifest.manifest_path(self.root))
        pending.write_text("pending\n", encoding="utf-8")
        reconciled = io.StringIO()
        with redirect_stdout(reconciled):
            rec_rc = manifest.cli(["reconcile", "--authority-root", str(self.root), "--project", "alpha"])
        self.assertEqual(rec_rc, 0, reconciled.getvalue())
        self.assertTrue(json.loads(reconciled.getvalue())["reconciled"])
        self.assertFalse(pending.exists())

    def test_dl58_repair_rebuilds_anchors_beside_well_formed_fence(self):
        self.ready_v1()
        auth = self.docker.find_container("mega2-auth-alpha")
        self.docker.containers.pop(auth["Id"])
        cid = self.stamp_service(self.docker.add_container("alpha-mega2-1", running=False), "mega2")
        self._owned_fence(cid)
        result = manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(result["repaired"], ["container"])
        self.assertTrue((self.root / "update-fence-state.json").exists())
        rebuilt = self.docker.find_container("mega2-auth-alpha")
        self.assertIsNotNone(rebuilt)
        self.assertTrue(rebuilt["State"]["Running"])
        (self.root / "update-fence-state.json").write_text("{}", encoding="utf-8")
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(caught.exception.code, "RESIDUAL_FENCE_STATE")
        self.assertTrue((self.root / "update-fence-state.json").exists())

    def test_dl58_reentry_leaves_originally_stopped_service_stopped(self):
        cid = self.stamp_service(self.docker.add_container("alpha-mega2-1", running=False), "mega2")
        self.docker.containers[cid]["HostConfig"]["RestartPolicy"]["Name"] = "no"
        self._owned_fence(cid, services={"mega2": service_snapshot("mega2", cid, was_running=False)})
        before = list(self.docker.calls)
        result = manifest.resume_fence_reentry(self.root, "update", self.docker, "alpha")
        self.assertEqual(result["restored"], ["mega2"])
        self.assertTrue(result["barrier_lifted"])
        self.assertFalse(self.docker.containers[cid]["State"]["Running"])
        self.assertEqual(self.docker.containers[cid]["HostConfig"]["RestartPolicy"]["Name"], "unless-stopped")
        self.assertFalse(any(call and call[0] == "start" for call in self.docker.calls[len(before):]))
        self.assertFalse((self.root / "update-fence-state.json").exists())

    def test_dl58_repair_refuses_scope_authority_root_conflict(self):
        self.ready_v1()
        (self.root / ".mega2-scope.json").write_text(
            json.dumps({
                "authority_schema": 1,
                "project": "alpha",
                "authority_root": "/elsewhere",
                "deployment_id": "dep-1",
                "binds": [],
            }),
            encoding="utf-8",
        )
        before = list(self.docker.calls)
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(caught.exception.code, "AUTHORITY_CONFLICT")
        self.assertIn("authority_root", caught.exception.message)
        self.assertEqual(mutating_calls(self.docker.calls[len(before):]), [])
        docs = (CARD / "docs" / "deployment.md").read_text(encoding="utf-8")
        zh = (CARD / "docs" / "deployment.zh.md").read_text(encoding="utf-8")
        self.assertIn("container_exit_failed", docs)
        self.assertIn("container_exit_failed", zh)
        self.assertIn("docker volume rm mega2-auth-", docs)
        self.assertIn("docker volume rm mega2-auth-", zh)
        self.assertIn("local anchor image", docs)
        self.assertIn("本地锚点镜像", zh)
        self.assertIn("--project", docs)
        self.assertIn("--project", zh)
        self.assertIn("unmanaged", docs)
        self.assertIn("unmanaged", zh)

    def test_dl58_contradictory_absent_snapshot_blocks_restore(self):
        self.write_manifest()
        cid = self.stamp_service(self.docker.add_container("alpha-mega2-1", running=True), "mega2")
        self.docker.containers[cid]["HostConfig"]["RestartPolicy"]["Name"] = "no"
        snapshot = service_snapshot("mega2", cid, existed=False, was_running=True)
        self._owned_fence(
            cid,
            phase="stage_b_mutating",
            db_restore_required=True,
            db_restore_started=False,
            db_restored=False,
            services={"mega2": snapshot},
        )
        calls = {"n": 0}

        def provider(root):
            calls["n"] += 1

        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.resume_fence_reentry(self.root, "update", self.docker, "alpha", db_restore=provider)
        self.assertEqual(caught.exception.code, "MANIFEST_CORRUPT")
        self.assertEqual(calls["n"], 0)
        self.assertTrue((self.root / "update-fence-state.json").exists())
        self.assertTrue(self.docker.containers[cid]["State"]["Running"])

    def test_dl58_missing_manifest_refuses_database_restore(self):
        cid = self.stamp_service(self.docker.add_container("alpha-mega2-1", running=False), "mega2")
        self.docker.containers[cid]["HostConfig"]["RestartPolicy"]["Name"] = "no"
        self._owned_fence(
            cid,
            deployment_id="dep-other",
            generation=99,
            phase="stage_b_mutating",
            db_restore_required=True,
            db_restore_started=False,
            db_restored=False,
        )
        calls = {"n": 0}

        def provider(root):
            calls["n"] += 1

        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.resume_fence_reentry(self.root, "update", self.docker, "alpha", db_restore=provider)
        self.assertEqual(caught.exception.code, "AUTHORITY_CONFLICT")
        self.assertEqual(calls["n"], 0)
        self.assertTrue((self.root / "update-fence-state.json").exists())
        self.assertFalse(self.docker.containers[cid]["State"]["Running"])

        self.ready_v1()
        with self.assertRaises(manifest.AuthorityError) as caught_session:
            with manifest.WriteAuthoritySession(
                "update",
                "alpha",
                docker=self.docker,
                authority_root=self.root,
                anchor_image="nginx:stable-alpine",
                db_restore=provider,
            ):
                self.fail("a missing matching generation must not authorize restore")
        self.assertEqual(caught_session.exception.code, "AUTHORITY_CONFLICT")
        self.assertEqual(calls["n"], 0)
        self.assertTrue((self.root / "update-fence-state.json").exists())

    def test_dl58_repair_refuses_compose_resource_label_conflict(self):
        self.ready_v1()
        auth = self.docker.find_container("mega2-auth-alpha")
        self.docker.containers.pop(auth["Id"])
        cid = self.docker.add_project_container("alpha", "mega2", "sha256:" + "b" * 64)
        self.docker.containers[cid]["Config"]["Labels"]["com.mega2.authority_root"] = "/other"
        self.docker.containers[cid]["Config"]["Labels"]["com.mega2.deployment_id"] = "dep-other"
        before = list(self.docker.calls)
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(caught.exception.code, "AUTHORITY_CONFLICT")
        self.assertEqual(mutating_calls(self.docker.calls[len(before):]), [])
        self.assertIsNone(self.docker.find_container("mega2-auth-alpha"))
        self.docker.containers.pop(cid)
        volume_name = "alpha_pgdata"
        self.docker.volumes[volume_name] = {
            "Name": volume_name,
            "Labels": {
                "com.docker.compose.project": "alpha",
                "com.mega2.authority_root": "/other",
                "com.mega2.deployment_id": "dep-other",
            },
        }
        before_volume = list(self.docker.calls)
        with self.assertRaises(manifest.AuthorityError) as caught_volume:
            manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(caught_volume.exception.code, "AUTHORITY_CONFLICT")
        self.assertEqual(mutating_calls(self.docker.calls[len(before_volume):]), [])
        self.assertIsNone(self.docker.find_container("mega2-auth-alpha"))

    def test_dl58_repair_refuses_multiple_or_incomplete_fences(self):
        self.ready_v1()
        auth = self.docker.find_container("mega2-auth-alpha")
        self.docker.containers.pop(auth["Id"])
        cid = self.stamp_service(self.docker.add_container("alpha-mega2-1", running=False), "mega2")
        fence = self._owned_fence(cid)
        backup = dict(fence)
        backup["op"] = "backup"
        (self.root / "backup-fence-state.json").write_text(json.dumps(backup), encoding="utf-8")
        before = list(self.docker.calls)
        with self.assertRaises(manifest.AuthorityError) as caught_many:
            manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(caught_many.exception.code, "RESIDUAL_FENCE_STATE")
        self.assertEqual(mutating_calls(self.docker.calls[len(before):]), [])
        self.assertTrue((self.root / "update-fence-state.json").exists())
        self.assertTrue((self.root / "backup-fence-state.json").exists())
        (self.root / "backup-fence-state.json").unlink()
        incomplete = dict(fence)
        incomplete.pop("services")
        incomplete["phase"] = "fencing_services_and_db"
        (self.root / "update-fence-state.json").write_text(json.dumps(incomplete), encoding="utf-8")
        before_incomplete = list(self.docker.calls)
        with self.assertRaises(manifest.AuthorityError) as caught_incomplete:
            manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(caught_incomplete.exception.code, "RESIDUAL_FENCE_STATE")
        self.assertEqual(mutating_calls(self.docker.calls[len(before_incomplete):]), [])
        self.assertIsNone(self.docker.find_container("mega2-auth-alpha"))

    def test_dl58_repair_keeps_owned_rollback_artifacts(self):
        self.ready_v1()
        auth = self.docker.find_container("mega2-auth-alpha")
        self.docker.containers.pop(auth["Id"])
        cid = self.stamp_service(self.docker.add_container("alpha-mega2-1", running=False), "mega2")
        tag = "mega2-rollback/alpha/mega2:tx1"
        self.docker.images[tag] = {"Id": self.docker.next_id(), "RepoTags": [tag], "RepoDigests": []}
        (self.root / "rollback-compose-tx1.yml").write_text("services: {}\n", encoding="utf-8")
        self._owned_fence(cid, services={"mega2": service_snapshot("mega2", cid, rollback_tag=tag)})
        result = manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(result["repaired"], ["container"])
        self.assertTrue((self.root / "update-fence-state.json").exists())
        self.assertTrue((self.root / "rollback-compose-tx1.yml").exists())
        self.assertIn(tag, self.docker.images)
        rebuilt = self.docker.find_container("mega2-auth-alpha")
        self.assertIsNotNone(rebuilt)
        self.docker.containers.pop(rebuilt["Id"])
        foreign = "mega2-rollback/alpha/mega2:other"
        self.docker.images[foreign] = {"Id": self.docker.next_id(), "RepoTags": [foreign], "RepoDigests": []}
        before = list(self.docker.calls)
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(caught.exception.code, "RESIDUAL_FENCE_STATE")
        self.assertEqual(mutating_calls(self.docker.calls[len(before):]), [])
        self.assertIn(foreign, self.docker.images)
        self.assertTrue((self.root / "rollback-compose-tx1.yml").exists())

    def test_dl58_reconcile_unwinds_only_a_new_lock_file(self):
        self.ready_v1()
        self._patch_docker()
        pending = manifest.pending_sync_path(manifest.manifest_path(self.root))
        pending.write_text("pending\n", encoding="utf-8")
        (self.root / "backup-fence-state.json").write_text("{}", encoding="utf-8")
        lock_path = self.root / ".lock"
        self.assertFalse(lock_path.exists())
        out = io.StringIO()
        with redirect_stdout(out):
            rc = manifest.cli(["reconcile", "--authority-root", str(self.root), "--project", "alpha"])
        self.assertEqual(rc, 3)
        self.assertEqual(json.loads(out.getvalue())["error"]["code"], "RESIDUAL_FENCE_STATE")
        self.assertFalse(lock_path.exists())
        lock_path.write_text("keep\n", encoding="utf-8")
        before_ino = lock_path.stat().st_ino
        out = io.StringIO()
        with redirect_stdout(out):
            rc_keep = manifest.cli(["reconcile", "--authority-root", str(self.root), "--project", "alpha"])
        self.assertEqual(rc_keep, 3)
        self.assertTrue(lock_path.exists())
        self.assertEqual(lock_path.stat().st_ino, before_ino)
        self.assertEqual(lock_path.read_text(encoding="utf-8"), "keep\n")

    def test_dl58_unlock_refuses_empty_host_identity(self):
        token = "a" * 64
        labels = {
            "com.mega2.lock_token": token,
            "com.mega2.owner_host_id": "host-a",
            "com.mega2.owner_boot_id": "boot-1",
            "com.mega2.owner_pid": "555",
            "com.mega2.owner_pid_starttime": "111",
            "com.mega2.authority_root": str(self.root),
        }
        lock_id = self.docker.add_container("mega2-lock-alpha", labels=labels)
        with self.assertRaises(manifest.AuthorityError) as caught_empty:
            manifest.authority_unlock(
                self.root,
                lock_id,
                token,
                self.docker,
                project="alpha",
                owner={"machine_id": "", "boot_id": "", "host_id": "host-a"},
                process_probe=lambda pid: (False, None),
            )
        self.assertEqual(caught_empty.exception.code, "LOCK_IDENTITY_MISMATCH")
        self.assertIn(lock_id, self.docker.containers)
        self.assertFalse(any(call and call[0] == "rm" for call in self.docker.calls))
        with self.assertRaises(manifest.AuthorityError) as caught_incomparable:
            manifest.authority_unlock(
                self.root,
                lock_id,
                token,
                self.docker,
                project="alpha",
                owner={"machine_id": "machine-a", "boot_id": "", "host_id": "host-a"},
                process_probe=lambda pid: (False, None),
            )
        self.assertEqual(caught_incomparable.exception.code, "LOCK_IDENTITY_MISMATCH")
        self.assertIn(lock_id, self.docker.containers)
        self.assertFalse(any(call and call[0] == "rm" for call in self.docker.calls))

    def test_dl58_saved_project_and_foreign_config_refs(self):
        image_id = hexid("img-saved-project")
        pinned = {"mega2": {"image_ref": "example/mega2:alpha", "image_id": image_id, "digest": "sha256:" + hexid("saved")}}
        doc = self.write_manifest(pinned=pinned)
        self.docker.pin_image("alpha", "mega2", image_id)
        self.docker.add_project_container("alpha", "mega2", image_id)
        (self.base / "deploy-state.json").write_text(
            json.dumps({"values": {"deployment.project_name": "beta", "images.mega2": "example/mega2:beta"}}),
            encoding="utf-8",
        )
        self.assertIsNone(manifest.load_config_refs(self.root))
        report = manifest.deployment_status(doc, docker=self.docker, config_refs=manifest.load_config_refs(self.root))
        self.assertEqual(report["services"]["mega2"]["classification"], "in_sync")
        (self.base / "deploy-state.json").write_text(
            json.dumps({"values": {"deployment.project_name": "alpha", "images.mega2": "example/mega2:alpha"}}),
            encoding="utf-8",
        )
        env = {
            "HOME": str(self.base),
            "MEGA2_DEPLOY_DIR": str(self.base),
            "MEGA2_LOCAL_AUTHORITY_DIR": str(self.local_auth),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        }
        previous = manifest.DockerClient
        manifest.DockerClient = lambda: self.docker
        self.addCleanup(lambda: setattr(manifest, "DockerClient", previous))
        old = {key: os.environ.get(key) for key in list(env) + ["MEGA2_PROJECT", "COMPOSE_PROJECT_NAME"]}
        os.environ.update(env)
        os.environ.pop("MEGA2_PROJECT", None)
        os.environ.pop("COMPOSE_PROJECT_NAME", None)
        self.addCleanup(lambda: [os.environ.__setitem__(k, v) if v is not None else os.environ.pop(k, None) for k, v in old.items()])
        self.assertEqual(manifest.default_project(), "alpha")
        out = io.StringIO()
        with redirect_stdout(out):
            rc = manifest.cli(["status", "--json"])
        self.assertEqual(rc, 0, out.getvalue())
        self.assertEqual(json.loads(out.getvalue())["project"], "alpha")
        sh = CARD / "scripts" / "deploy_local" / "sh_40_ops.sh"
        shell_env = os.environ.copy()
        shell_env.update(env)
        shell_env.pop("MEGA2_PROJECT", None)
        shell_env.pop("COMPOSE_PROJECT_NAME", None)
        proc = subprocess.run(
            ["bash", "-c", 'source "$1"; dl_default_project', "bash", str(sh)],
            capture_output=True,
            text=True,
            env=shell_env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "alpha")

    def test_dl58_status_and_repair_mutant_gaps(self):
        self.ready_v1()
        auth = self.docker.find_container("mega2-auth-alpha")
        auth["Config"]["Labels"] = dict(auth["Config"]["Labels"])
        auth["Config"]["Labels"]["com.mega2.deployment_id"] = "dep-other"
        before = list(self.docker.calls)
        with self.assertRaises(manifest.AuthorityError) as caught_container:
            manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(caught_container.exception.code, "AUTHORITY_CONFLICT")
        self.assertEqual(mutating_calls(self.docker.calls[len(before):]), [])
        auth["Config"]["Labels"]["com.mega2.deployment_id"] = "dep-1"
        self.write_intent(deployment_id="dep-1", project="beta")
        before_intent = list(self.docker.calls)
        with self.assertRaises(manifest.AuthorityError) as caught_intent:
            manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(caught_intent.exception.code, "AUTHORITY_CONFLICT")
        self.assertEqual(mutating_calls(self.docker.calls[len(before_intent):]), [])
        manifest.claim_intent_path(self.root).unlink()
        cid = self.stamp_service(self.docker.add_container("alpha-mega2-1", running=False), "mega2")
        self._owned_fence(cid, generation=7)
        with self.assertRaises(manifest.AuthorityError) as caught_generation:
            manifest.resume_fence_reentry(self.root, "update", self.docker, "alpha")
        self.assertEqual(caught_generation.exception.code, "AUTHORITY_CONFLICT")
        self.assertTrue((self.root / "update-fence-state.json").exists())
        self._owned_fence(cid, deployment_id="dep-other")
        with self.assertRaises(manifest.AuthorityError) as caught_deployment:
            manifest.resume_fence_reentry(self.root, "update", self.docker, "alpha")
        self.assertEqual(caught_deployment.exception.code, "AUTHORITY_CONFLICT")
        fence = json.loads((self.root / "update-fence-state.json").read_text(encoding="utf-8"))
        fence.pop("deployment_id")
        (self.root / "update-fence-state.json").write_text(json.dumps(fence), encoding="utf-8")
        self.docker.containers.pop(auth["Id"])
        with self.assertRaises(manifest.AuthorityError) as caught_repair_fence:
            manifest.authority_repair(self.root, "alpha", self.docker, anchor_image="nginx:stable-alpine")
        self.assertEqual(caught_repair_fence.exception.code, "RESIDUAL_FENCE_STATE")
        (self.root / "update-fence-state.json").unlink()

        mega_id = hexid("img-mega2-mutant")
        init_id = hexid("img-init-mutant")
        pinned = {
            "mega2": {"image_ref": "example/mega2:latest", "image_id": mega_id, "digest": "sha256:" + hexid("mm")},
            "website-db-init": {
                "image_ref": "example/website-db-init:latest",
                "image_id": init_id,
                "digest": "sha256:" + hexid("im"),
            },
        }
        doc = self._rewrite_manifest(pinned_images=pinned)
        self.docker.pin_image("alpha", "mega2", mega_id)
        self.docker.add_project_container("alpha", "mega2", mega_id)
        self.docker.pin_image("alpha", "website-db-init", init_id)
        init_cid = self.docker.add_project_container("alpha", "website-db-init", hexid("stale-init"), running=False)
        self.docker.containers[init_cid]["State"]["Status"] = "exited"
        self.docker.containers[init_cid]["State"]["ExitCode"] = 0
        stale = manifest.deployment_status(doc, docker=self.docker)
        self.assertNotEqual(stale["services"]["website-db-init"]["classification"], "in_sync")
        self.docker.containers[init_cid]["Image"] = init_id
        self.docker.containers[init_cid]["Config"]["Image"] = init_id
        drifted = manifest.deployment_status(
            doc, docker=self.docker, config_refs={"website-db-init": "example/website-db-init:other"}
        )
        self.assertEqual(drifted["services"]["website-db-init"]["classification"], "container_exited")
        self._patch_docker()
        pending = manifest.pending_sync_path(manifest.manifest_path(self.root))
        pending.write_text("pending\n", encoding="utf-8")
        out = io.StringIO()
        with redirect_stdout(out):
            rc = manifest.cli(["reconcile", "--authority-root", str(self.root), "--project", "beta"])
        self.assertEqual(rc, 3)
        self.assertEqual(json.loads(out.getvalue())["error"]["code"], "AUTHORITY_CONFLICT")
        self.assertTrue(pending.exists())

    def test_dl58_reconcile_completes_when_docker_is_unreachable(self):
        self.ready_v1()

        class UnreachableDocker:
            def run(self, *args):
                return 1, "", "Cannot connect to the Docker daemon at unix:///var/run/docker.sock"

        self._patch_docker(UnreachableDocker())
        pending = manifest.pending_sync_path(manifest.manifest_path(self.root))
        pending.write_text("pending\n", encoding="utf-8")
        out = io.StringIO()
        with redirect_stdout(out):
            rc = manifest.cli(["reconcile", "--authority-root", str(self.root), "--project", "alpha"])
        self.assertEqual(rc, 0, out.getvalue())
        self.assertTrue(json.loads(out.getvalue())["reconciled"])
        self.assertFalse(pending.exists())
        self.assertEqual(self.lock_names(), [])
        pending.write_text("pending\n", encoding="utf-8")
        (self.root / "backup-fence-state.json").write_text("{}", encoding="utf-8")
        out = io.StringIO()
        with redirect_stdout(out):
            refused = manifest.cli(["reconcile", "--authority-root", str(self.root), "--project", "alpha"])
        self.assertEqual(refused, 3)
        self.assertEqual(json.loads(out.getvalue())["error"]["code"], "RESIDUAL_FENCE_STATE")
        self.assertTrue(pending.exists())


class ShellEntryPointTests(unittest.TestCase):
    """The sh_40_ops.sh adapters stay reachable as a real entry point."""

    def test_dl58_shell_entry_point_dispatches(self):
        sh = CARD / "scripts" / "deploy_local" / "sh_40_ops.sh"
        proc = subprocess.run(["bash", str(sh), "manifest", "version"], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["schema_version"], 1)
        refused = subprocess.run(["bash", str(sh), "authority", "bogus"], capture_output=True, text=True)
        self.assertEqual(refused.returncode, 2, refused.stderr)
        self.assertIn("usage:", refused.stderr)
        bare = subprocess.run(["bash", str(sh), "authority"], capture_output=True, text=True)
        self.assertEqual(bare.returncode, 2, bare.stderr)
        self.assertIn("usage:", bare.stderr)

    def test_dl15_final_tui_run_keeps_the_write_guard(self):
        """The last tui_run definition must be the guarded one, wrapped once."""
        src = CARD / "scripts" / "deploy_local"
        bundle = [CARD / "deploy-local.sh"]
        modular = [src / name for name in (
            "sh_00_base.sh", "sh_20_platform.sh", "sh_30_tui.sh", "sh_40_ops.sh", "sh_10_wizard.sh",
        )]
        script = (
            'for part in "$@"; do source "$part"; done; :; '
            "declare -f tui_run; echo ==ORIG==; declare -f dl15_orig_tui_run; echo ==CALLS==; "
            'TUI_LOG=""; docker_compose() { :; }; '
            'dl15_run_guarded() { printf "guard:%s\\n" "$*"; }; '
            "tui_run docker_compose up -d; tui_run docker_compose down -v; "
            "tui_run docker_compose down; tui_run docker_compose config --quiet"
        )
        for label, parts in (("bundle", bundle), ("modular", modular)):
            with self.subTest(source=label):
                proc = subprocess.run(
                    ["bash", "-c", script, "bash", *map(str, parts)], capture_output=True, text=True,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                outer, rest = proc.stdout.split("==ORIG==\n")
                original, calls = rest.split("==CALLS==\n")
                self.assertIn('dl15_run_guarded "$op" dl15_orig_tui_run "$@"', outer)
                self.assertIn("dl28_redact_stream", original)
                self.assertNotIn("dl15_", original.replace("dl15_orig_tui_run ()", ""))
                self.assertEqual(calls.splitlines(), [
                    "guard:deploy dl15_orig_tui_run docker_compose up -d",
                    "guard:wipe dl15_orig_tui_run docker_compose down -v",
                ])

    def _run_guarded(self, helper, extra=""):
        """Run dl15_run_guarded with a stand-in lock helper; a hang fails the test."""
        sh = CARD / "scripts" / "deploy_local" / "sh_40_ops.sh"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stub = root / "helper.py"
            stub.write_text(
                "import sys, time\nfrom pathlib import Path\n"
                "ready = Path(sys.argv[sys.argv.index('--ready') + 1])\n" + helper,
                encoding="utf-8",
            )
            script = (
                'source "$1"; STUB="$2"; PROJECT=alpha; dl15_manifest_py() { printf "%s\\n" "$STUB"; }; '
                + extra
                + 'rc=0; dl15_run_guarded deploy echo mutated || rc=$?; echo "rc=$rc"'
            )
            env = {**os.environ, "HOME": tmp, "TMPDIR": tmp, "MEGA2_DEPLOY_DIR": str(root / "deploy")}
            for name in ("DL45_DRY_RUN", "MEGA2_TLS_DRY_RUN", "DEPLOY_DIR"):
                env.pop(name, None)
            try:
                proc = subprocess.run(
                    ["bash", "-c", script, "bash", str(sh), str(stub)],
                    capture_output=True, text=True, env=env, timeout=5,
                )
            except subprocess.TimeoutExpired:
                self.fail("dl15_run_guarded hung on the release fifo")
            self.assertEqual(list(root.glob("dl15-hold.*")), [])
            return proc

    def test_dl15_refused_guard_returns_without_fifo_reader(self):
        silent = self._run_guarded("sys.exit(3)\n")
        self.assertEqual(silent.stdout, "rc=2\n", silent.stderr)
        self.assertIn("write-authority session did not start", silent.stderr)
        refused = self._run_guarded("ready.write_text('LOCK_HELD: busy\\n')\nsys.exit(3)\n")
        self.assertEqual(refused.stdout, "rc=2\n", refused.stderr)
        self.assertIn("LOCK_HELD: busy", refused.stderr)

    def test_dl15_unready_live_helper_is_stopped(self):
        # Skip the 30 s poll delay; the helper never reports and never exits.
        stuck = self._run_guarded("time.sleep(60)\n", extra="sleep() { :; }; ")
        self.assertEqual(stuck.stdout, "rc=2\n", stuck.stderr)

    def test_dl15_helper_lost_after_ready_fails_without_hanging(self):
        lost = self._run_guarded("ready.write_text('ok\\n')\nsys.exit(7)\n")
        self.assertEqual(lost.stdout, "mutated\nrc=7\n", lost.stderr)

    def test_dl15_granted_guard_releases_the_helper(self):
        helper = (
            "ready.write_text('ok\\n')\ntime.sleep(0.2)\n"
            "text = open(sys.argv[sys.argv.index('--release-fifo') + 1]).read()\n"
            "sys.exit(0 if text == 'release\\n' else 9)\n"
        )
        granted = self._run_guarded(helper)
        self.assertEqual(granted.stdout, "mutated\nrc=0\n", granted.stderr)


if __name__ == "__main__":
    unittest.main()
