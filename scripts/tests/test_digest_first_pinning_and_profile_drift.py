"""DL-104 tests: --accept-image-drift re-pin, profile drift and real compose."""

import hashlib
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
import uuid
from pathlib import Path

CARD = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(CARD / "scripts"))
from deploy_local.py import compose_gen, download_pull, manifest


def hexid(seed):
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


class FakeDocker:
    def __init__(self):
        self.calls = []
        self.images = {}
        self.containers = {}
        self.volumes = {}
        self.running = {}
        self.shell = {}
        self.on_call = None
        self.counter = 0
        self.fail_tags = set()
        self.platform = "linux/arm64"
        self.up_rc = 0
        self.up_err = ""

    def next_id(self):
        self.counter += 1
        return hexid("fake-%d" % self.counter)

    def add_image(self, ref, image_id=None, repo_digests=None):
        image_id = image_id or self.next_id()
        self.images[ref] = {"Id": image_id, "Os": "linux", "Architecture": self.platform.split("/")[1], "RepoTags": [ref], "RepoDigests": list(repo_digests or [])}
        return image_id

    def add_container(self, name, image="img:one", labels=None, running=True, mounts=None):
        cid = self.next_id()
        self.containers[cid] = {
            "Id": cid,
            "Name": "/" + name,
            "Image": image,
            "Config": {"Image": image, "Labels": dict(labels or {})},
            "State": {"Running": running},
            "HostConfig": {"RestartPolicy": {"Name": "always"}},
            "Mounts": list(mounts or []),
        }
        return cid

    def find_container(self, ref):
        if ref in self.containers:
            return self.containers[ref]
        for container in self.containers.values():
            if str(container.get("Name", "")).lstrip("/") == ref:
                return container
        return None

    def find_image(self, ref):
        if ref in self.images:
            return self.images[ref]
        bare = ref.split(":", 1)[1] if str(ref).startswith("sha256:") else ref
        for image in self.images.values():
            image_id = str(image["Id"])
            image_bare = image_id.split(":", 1)[1] if image_id.startswith("sha256:") else image_id
            if image_id == ref or image_bare == bare:
                return image
            if ref in image.get("RepoTags", []) or ref in image.get("RepoDigests", []):
                return image
        return None

    def run(self, *args):
        args = tuple(str(a) for a in args)
        self.calls.append(args)
        if self.on_call is not None:
            override = self.on_call(args)
            if override is not None:
                return override
        if not args:
            return 1, "", "no args"
        head = args[0]
        if head == "version":
            return 0, self.platform + "\n", ""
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
        if head == "image" and len(args) >= 2 and args[1] == "inspect":
            image = self.find_image(args[2])
            if image is None:
                return 1, "", "Error: No such image: " + args[2]
            return 0, json.dumps([image]), ""
        if head == "image" and len(args) >= 2 and args[1] == "tag":
            if args[3] in self.fail_tags:
                return 1, "", "tag failed"
            image = self.find_image(args[2])
            if image is None:
                return 1, "", "Error: No such image"
            target = dict(image)
            target["RepoTags"] = [args[3]]
            self.images[args[3]] = target
            return 0, "", ""
        if head == "image" and len(args) >= 2 and args[1] == "rm":
            self.images.pop(args[-1], None)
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
        if head == "rm":
            container = self.find_container(args[-1])
            if container is None:
                return 1, "", "Error: No such container"
            self.containers.pop(container["Id"], None)
            return 0, args[-1], ""
        if head == "ps":
            return 0, "", ""
        if head == "compose":
            if "pull" in args:
                refs = [token for token in args if "@sha256:" in token]
                for index, token in enumerate(args):
                    if token == "-f" and index + 1 < len(args):
                        path = Path(args[index + 1])
                        if path.is_file():
                            for line in path.read_text(encoding="utf-8").splitlines():
                                stripped = line.strip()
                                if stripped.startswith("image:") and "@sha256:" in stripped:
                                    refs.append(stripped.split("image:", 1)[1].strip())
                for token in refs:
                    if self.find_image(token) is None:
                        self.add_image(token)
            if "up" in args:
                if self.up_rc:
                    return self.up_rc, "", self.up_err or "compose up failed"
                project = args[args.index("-p") + 1] if "-p" in args else ""
                files = [args[i + 1] for i, item in enumerate(args) if item == "-f" and i + 1 < len(args)]
                running = {}
                for path in files:
                    file_path = Path(path)
                    if not file_path.is_file():
                        continue
                    text = file_path.read_text(encoding="utf-8")
                    service = None
                    for line in text.splitlines():
                        stripped = line.strip()
                        if stripped.endswith(":") and not stripped.startswith("image:"):
                            service = stripped[:-1]
                        if stripped.startswith("image:") and service:
                            ref = stripped.split("image:", 1)[1].strip()
                            image = self.find_image(ref)
                            running[service] = None if image is None else image["Id"]
                self.running[project] = running
            return 0, "", ""
        return 0, "", ""

    def run_container(self, args):
        if "--rm" in args:
            image = args[args.index("--entrypoint") + 2]
            return (0, "", "") if self.shell.get(image, True) else (127, "", "no sleep")
        name = args[args.index("--name") + 1]
        labels = {}
        for index, item in enumerate(args):
            if item == "--label":
                key, _, value = args[index + 1].partition("=")
                labels[key] = value
        image = args[args.index("--entrypoint") + 2]
        mounts = []
        if "--mount" in args:
            spec = args[args.index("--mount") + 1]
            fields = dict(part.split("=", 1) if "=" in part else (part, "") for part in spec.split(","))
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


class FakeRegistry:
    def __init__(self, digests):
        self.digests = dict(digests)
        self.calls = []

    def resolve(self, repo, platform, tag=None):
        self.calls.append((repo, platform, tag))
        keyed = (repo, platform, tag)
        if keyed in self.digests:
            return self.digests[keyed]
        keyed = (repo, tag)
        if keyed in self.digests:
            return self.digests[keyed]
        if repo in self.digests:
            return self.digests[repo]
        raise AssertionError("unexpected registry resolution for %s:%s" % (repo, tag))


def shared_ref_mutations(calls, shared_refs):
    bad = []
    for args in calls:
        if not args:
            continue
        if args[0] == "image" and len(args) >= 2 and args[1] == "tag":
            destination = args[-1]
            if destination in shared_refs or destination.endswith(":latest"):
                bad.append(args)
        if args[0] == "image" and len(args) >= 2 and args[1] == "pull":
            if args[2] in shared_refs or args[2].endswith(":latest"):
                bad.append(args)
    return bad


class ProfileDriftTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "secrets" / "alpha"
        self.root.mkdir(parents=True)
        self.docker = FakeDocker()
        self.local_auth = self.base / "local-auth"
        self.local_auth.mkdir()
        self._prev_local_auth = os.environ.get("MEGA2_LOCAL_AUTHORITY_DIR")
        os.environ["MEGA2_LOCAL_AUTHORITY_DIR"] = str(self.local_auth)
        self.addCleanup(self._restore_local_auth)
        self.files = [self.base / "linux-storage-only-compose.yml"]
        self.files[0].write_text("services:\n  mega2:\n    image: genedna/mega2:latest\n", encoding="utf-8")
        self.digests = {
            "genedna/mega2": hexid("digest-mega2"),
            "postgres": hexid("digest-postgres"),
            "genedna/megaui": hexid("digest-megaui"),
            "genedna/megaui-db-init": hexid("digest-db-init"),
            "genedna/megaui-views": hexid("digest-views"),
        }
        self.image_refs = {
            "mega2": "genedna/mega2:latest",
            "postgres": "postgres:18.7-alpine3.24",
        }
        self.expanded_refs = dict(self.image_refs)
        self.expanded_refs.update(
            {
                "megaui-next": "genedna/megaui:latest",
                "website-db-init": "genedna/megaui-db-init:latest",
                "views": "genedna/megaui-views:latest",
            }
        )
        self.registry = FakeRegistry(self.digests)
        self.doc = self.write_manifest()
        override = self.root / "pinned-images-override.yml"
        override.write_text(manifest.render_pinned_override("alpha", ["mega2", "postgres"]), encoding="utf-8")
        self.establish_authority()

    def _restore_local_auth(self):
        if self._prev_local_auth is None:
            os.environ.pop("MEGA2_LOCAL_AUTHORITY_DIR", None)
        else:
            os.environ["MEGA2_LOCAL_AUTHORITY_DIR"] = self._prev_local_auth

    def establish_authority(self):
        labels = manifest.expected_labels("alpha", "dep-1", str(self.root))
        self.docker.volumes["mega2-auth-alpha"] = {"Name": "mega2-auth-alpha", "Labels": labels}
        self.docker.add_image("nginx:stable-alpine")
        self.docker.add_container(
            "mega2-auth-alpha",
            image="nginx:stable-alpine",
            labels=labels,
            mounts=[{
                "Type": "volume",
                "Name": "mega2-auth-alpha",
                "Destination": "/var/run/mega2-authority-pin",
                "RW": False,
            }],
        )
        manifest.establish_local_authority_record(
            "dep-1", "alpha", str(self.root), self.docker, fsync_parent=lambda path: None
        )

    def pin_entry(self, service, ref, image_id, digest_hex, digest_ref, add_image=False):
        entry = {
            "image_ref": ref,
            "image_id": image_id,
            "digest": "sha256:" + digest_hex,
            "digest_ref": digest_ref,
            "repo_digests": [digest_ref],
            "current_tag": manifest.pinned_tag("alpha", service),
        }
        if add_image:
            self.docker.add_image(digest_ref, image_id=image_id)
            self.docker.add_image(entry["current_tag"], image_id=image_id)
        return entry

    def write_manifest(self, pinned=None):
        path = manifest.manifest_path(self.root)
        if path.exists():
            doc = manifest.load_manifest(path)
        else:
            doc = manifest.new_manifest("dep-1", "alpha", str(self.root), now="2026-01-01T00:00:00Z")
        if pinned is None:
            pinned = {}
            for service, repo in (("mega2", "genedna/mega2"), ("postgres", "postgres")):
                ref = self.image_refs[service]
                digest_hex = self.digests[repo]
                pinned[service] = self.pin_entry(
                    service,
                    ref,
                    hexid("pin-" + service),
                    digest_hex,
                    repo + "@sha256:" + digest_hex,
                    add_image=True,
                )
        doc["pinned_images"] = pinned
        return manifest.sync_manifest_durable(path, doc, fsync_parent=lambda path: None)

    def plan(self, op, refs, **kwargs):
        kwargs.setdefault("registry", self.registry)
        kwargs.setdefault("platform", "linux/arm64")
        return manifest.plan_pinned_entry(
            op,
            "alpha",
            self.files,
            sorted(refs),
            refs,
            pull="always",
            authority_root=self.root,
            manifest_doc=self.doc,
            docker=self.docker,
            **kwargs,
        )

    def test_dl104_accept_drift_repins_current_to_remote_digest(self):
        old_digest = self.digests["genedna/mega2"]
        new_digest = hexid("digest-mega2-v2")
        self.registry.digests[("genedna/mega2", "v2")] = new_digest
        stale_id = hexid("stale-local-v2")
        self.docker.add_image(
            "genedna/mega2:v2",
            image_id=stale_id,
            repo_digests=["genedna/mega2@sha256:" + old_digest],
        )
        new_id = self.docker.add_image("genedna/mega2@sha256:" + new_digest)
        drifted = dict(self.image_refs)
        drifted["mega2"] = "genedna/mega2:v2"
        observed = {"candidate": ""}

        def hook(args):
            if args[0] == "compose" and "pull" in args:
                candidate = [args[i + 1] for i, item in enumerate(args) if item == "-f"][-1]
                observed["candidate"] = Path(candidate).read_text(encoding="utf-8")

        self.docker.on_call = hook
        result = self.plan(
            "deploy",
            drifted,
            accept_image_drift=True,
            tx_id="tx-accept",
            now="2026-01-01T00:02:00Z",
        )
        self.assertIn(("genedna/mega2", "linux/arm64", "v2"), self.registry.calls)
        self.assertIn("image: genedna/mega2@sha256:" + new_digest, observed["candidate"])
        self.assertIn("pull_policy: missing", observed["candidate"])
        pinned = result["manifest"]["pinned_images"]["mega2"]
        self.assertEqual(pinned["image_id"], new_id)
        self.assertNotEqual(pinned["image_id"], stale_id)
        self.assertEqual(pinned["image_ref"], "genedna/mega2:v2")
        self.assertEqual(pinned["digest"], "sha256:" + new_digest)
        self.assertNotEqual(pinned["digest"], "sha256:" + old_digest)
        self.assertEqual(self.docker.images[manifest.pinned_tag("alpha", "mega2")]["Id"], new_id)
        self.assertEqual(result["manifest"]["pinned_images"]["postgres"]["image_id"], hexid("pin-postgres"))
        self.assertEqual(result["drift"]["drift"], [])
        self.assertEqual(result["drift"]["unpinned"], [])
        self.assertEqual(result["pull_plan"]["cli_pull"], "never")
        self.assertEqual(result["argv"][result["argv"].index("--pull") + 1], "never")
        self.assertIn(str(self.root / "pinned-images-override.yml"), result["argv"])
        self.assertFalse((self.root / "candidate-compose-tx-accept.yml").exists())
        self.assertEqual(
            manifest.load_manifest(manifest.manifest_path(self.root))["pinned_images"]["mega2"]["image_id"], new_id
        )

    def test_dl104_repin_never_modifies_shared_latest(self):
        new_digest = hexid("digest-mega2-v2")
        self.registry.digests[("genedna/mega2", "v2")] = new_digest
        self.docker.add_image("genedna/mega2:latest", image_id=hexid("shared-latest"))
        self.docker.add_image("genedna/mega2:v2", image_id=hexid("shared-v2"))
        self.docker.add_image("genedna/mega2@sha256:" + new_digest)
        drifted = dict(self.image_refs)
        drifted["mega2"] = "genedna/mega2:v2"
        self.plan("start", drifted, accept_image_drift=True, tx_id="tx-shared", now="2026-01-01T00:02:00Z")
        shared = {"genedna/mega2:latest", "genedna/mega2:v2"}
        self.assertEqual(shared_ref_mutations(self.docker.calls, shared), [])
        self.assertEqual(self.docker.images["genedna/mega2:latest"]["Id"], hexid("shared-latest"))
        self.assertEqual(self.docker.images["genedna/mega2:v2"]["Id"], hexid("shared-v2"))
        pull_calls = [call for call in self.docker.calls if call[0] == "compose" and "pull" in call]
        self.assertEqual(len(pull_calls), 1)
        self.assertIn("candidate-compose-tx-shared.yml", " ".join(pull_calls[0]))

    def test_dl104_profile_expansion_unpinned_service_drift(self):
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.check_image_drift(
                self.doc, self.expanded_refs, self.docker, project="alpha", authority_root=self.root
            )
        self.assertEqual(caught.exception.code, "UNPINNED_SERVICE_DRIFT")
        message = str(caught.exception)
        self.assertIn("--accept-image-drift", message)
        for service in ("megaui-next", "website-db-init", "views"):
            self.assertIn(service, message)
        pull_calls = [call for call in self.docker.calls if call[0] == "compose"]
        self.assertEqual(pull_calls, [])
        self.assertFalse(any(call[0] == "image" and call[1] == "tag" for call in self.docker.calls))
        with self.assertRaises(manifest.AuthorityError) as caught_plan:
            manifest.plan_pinned_entry(
                "deploy",
                "alpha",
                self.files,
                sorted(self.expanded_refs),
                self.expanded_refs,
                pull="always",
                authority_root=self.root,
                manifest_doc=self.doc,
                docker=self.docker,
            )
        self.assertEqual(caught_plan.exception.code, "UNPINNED_SERVICE_DRIFT")
        self.assertEqual(self.registry.calls, [])

    def test_dl104_accept_pins_new_services_digest_first(self):
        new_ids = {}
        for service, repo in (
            ("megaui-next", "genedna/megaui"),
            ("website-db-init", "genedna/megaui-db-init"),
            ("views", "genedna/megaui-views"),
        ):
            new_ids[service] = self.docker.add_image(repo + "@sha256:" + self.digests[repo])
        old_mega2_tag = self.docker.images[manifest.pinned_tag("alpha", "mega2")]["Id"]
        observed = {"candidate": ""}

        def hook(args):
            if args[0] == "compose" and "pull" in args:
                candidate = [args[i + 1] for i, item in enumerate(args) if item == "-f"][-1]
                observed["candidate"] = Path(candidate).read_text(encoding="utf-8")

        self.docker.on_call = hook
        result = self.plan(
            "deploy",
            self.expanded_refs,
            accept_image_drift=True,
            tx_id="tx-expand",
            now="2026-01-01T00:03:00Z",
        )
        self.assertEqual(
            sorted(repo for repo, _platform, _tag in self.registry.calls),
            ["genedna/megaui", "genedna/megaui-db-init", "genedna/megaui-views"],
        )
        pull_calls = [call for call in self.docker.calls if call[0] == "compose" and "pull" in call]
        self.assertEqual(len(pull_calls), 1)
        pull_argv = list(pull_calls[0][pull_calls[0].index("pull") + 1 :])
        # DL-87 R4 keeps Compose service pulls free of --platform; the
        # candidate Compose file still carries the requested platform.
        self.assertNotIn("--platform", pull_argv)
        self.assertEqual(sorted(pull_argv), ["megaui-next", "views", "website-db-init"])
        for service, repo in (
            ("megaui-next", "genedna/megaui"),
            ("website-db-init", "genedna/megaui-db-init"),
            ("views", "genedna/megaui-views"),
        ):
            self.assertIn(f"image: {repo}@sha256:{self.digests[repo]}", observed["candidate"])
        pinned = result["manifest"]["pinned_images"]
        self.assertEqual(sorted(pinned), sorted(self.expanded_refs))
        for service, image_id in new_ids.items():
            self.assertEqual(pinned[service]["image_id"], image_id)
            self.assertEqual(self.docker.images[manifest.pinned_tag("alpha", service)]["Id"], image_id)
        self.assertEqual(pinned["mega2"]["image_id"], hexid("pin-mega2"))
        self.assertEqual(self.docker.images[manifest.pinned_tag("alpha", "mega2")]["Id"], old_mega2_tag)
        self.assertEqual(result["drift"]["drift"], [])
        self.assertEqual(result["drift"]["unpinned"], [])
        self.assertTrue((self.root / "pinned-images-override.yml").exists())
        override = (self.root / "pinned-images-override.yml").read_text(encoding="utf-8")
        for service in self.expanded_refs:
            self.assertIn(f"image: mega2-active/alpha/{service}:current", override)
        self.assertEqual(result["pull_plan"]["cli_pull"], "never")

    def test_dl104_wrong_current_image_id_blocked(self):
        tag = manifest.pinned_tag("alpha", "mega2")
        self.docker.images[tag] = {"Id": hexid("tampered"), "RepoTags": [tag], "RepoDigests": []}
        before = len(self.docker.calls)
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.plan_pinned_entry(
                "start",
                "alpha",
                self.files,
                ["mega2", "postgres"],
                self.image_refs,
                pull="always",
                authority_root=self.root,
                manifest_doc=self.doc,
                docker=self.docker,
            )
        self.assertEqual(caught.exception.code, "IMAGE_DRIFT_BLOCKED")
        self.assertIn("--accept-image-drift", str(caught.exception))
        mutations = [
            call
            for call in self.docker.calls[before:]
            if call[0] == "image" and len(call) > 1 and call[1] in ("tag", "pull")
        ]
        self.assertEqual(mutations, [])
        self.assertEqual(self.docker.images[tag]["Id"], hexid("tampered"))

    def test_dl104_accept_repins_redirected_current_tag(self):
        tag = manifest.pinned_tag("alpha", "mega2")
        self.docker.images[tag] = {"Id": hexid("tampered"), "RepoTags": [tag], "RepoDigests": []}
        new_digest = hexid("digest-mega2-redirect")
        self.registry.digests["genedna/mega2"] = new_digest
        new_id = self.docker.add_image("genedna/mega2@sha256:" + new_digest)
        result = self.plan("start", self.image_refs, accept_image_drift=True, tx_id="tx-redirect")
        self.assertIn(("genedna/mega2", "linux/arm64", "latest"), self.registry.calls)
        self.assertEqual(result["manifest"]["pinned_images"]["mega2"]["image_id"], new_id)
        self.assertEqual(self.docker.images[tag]["Id"], new_id)
        self.assertEqual(result["drift"]["drift"], [])
        self.assertEqual(result["pull_plan"]["cli_pull"], "never")

    def test_dl104_accept_keeps_pinned_image_missing(self):
        tag = manifest.pinned_tag("alpha", "mega2")
        self.docker.images.pop(tag, None)
        digest_ref = "genedna/mega2@sha256:" + self.digests["genedna/mega2"]
        self.docker.images.pop(digest_ref, None)
        self.docker.images.pop(hexid("pin-mega2"), None)
        with self.assertRaises(manifest.AuthorityError) as caught:
            self.plan("start", self.image_refs, accept_image_drift=True)
        self.assertEqual(caught.exception.code, "PINNED_IMAGE_MISSING")
        self.assertEqual(self.registry.calls, [])

    def test_dl104_mixed_tags_resolve_independently(self):
        mega_digest = hexid("digest-mega2-v2")
        pg_digest = hexid("digest-postgres-19")
        self.registry.digests[("genedna/mega2", "v2")] = mega_digest
        self.registry.digests[("postgres", "19")] = pg_digest
        mega_id = self.docker.add_image("genedna/mega2@sha256:" + mega_digest)
        pg_id = self.docker.add_image("postgres@sha256:" + pg_digest)
        drifted = {"mega2": "genedna/mega2:v2", "postgres": "postgres:19"}
        result = self.plan("deploy", drifted, accept_image_drift=True, tx_id="tx-mixed")
        self.assertIn(("genedna/mega2", "linux/arm64", "v2"), self.registry.calls)
        self.assertIn(("postgres", "linux/arm64", "19"), self.registry.calls)
        self.assertEqual(result["manifest"]["pinned_images"]["mega2"]["digest"], "sha256:" + mega_digest)
        self.assertEqual(result["manifest"]["pinned_images"]["postgres"]["digest"], "sha256:" + pg_digest)
        self.assertEqual(self.docker.images[manifest.pinned_tag("alpha", "mega2")]["Id"], mega_id)
        self.assertEqual(self.docker.images[manifest.pinned_tag("alpha", "postgres")]["Id"], pg_id)
        self.assertEqual(result["drift"]["drift"], [])
        self.assertEqual(result["pull_plan"]["cli_pull"], "never")

    def test_dl104_project_b_latest_refresh_keeps_project_a_image_id(self):
        pinned_a = hexid("pin-mega2")
        tag_a = manifest.pinned_tag("alpha", "mega2")
        self.assertEqual(self.docker.images[tag_a]["Id"], pinned_a)
        started = manifest.execute_ops_entry(
            "start",
            project="alpha",
            authority_root=self.root,
            image_refs=self.image_refs,
            files=self.files,
            services=["mega2", "postgres"],
            pull="always",
            docker=self.docker,
            registry=self.registry,
        )
        self.assertEqual(started["executed"]["rc"], 0)
        self.assertIn(str(self.root / "pinned-images-override.yml"), started["argv"])
        self.assertEqual(self.docker.running["alpha"]["mega2"], pinned_a)
        image_b = hexid("project-b-latest")
        self.docker.images["genedna/mega2:latest"] = {
            "Id": image_b,
            "RepoTags": ["genedna/mega2:latest"],
            "RepoDigests": [],
        }
        before = len(self.docker.calls)
        result = manifest.plan_pinned_entry(
            "start",
            "alpha",
            self.files,
            ["mega2", "postgres"],
            self.image_refs,
            pull="always",
            authority_root=self.root,
            manifest_doc=manifest.load_manifest(manifest.manifest_path(self.root)),
            docker=self.docker,
            registry=FakeRegistry({}),
        )
        again = manifest.execute_ops_entry(
            "start",
            project="alpha",
            authority_root=self.root,
            image_refs=self.image_refs,
            files=self.files,
            services=["mega2", "postgres"],
            pull="always",
            docker=self.docker,
            registry=FakeRegistry({}),
        )
        self.assertEqual(self.docker.images[tag_a]["Id"], pinned_a)
        self.assertEqual(self.docker.images["genedna/mega2:latest"]["Id"], image_b)
        self.assertEqual(result["manifest"]["pinned_images"]["mega2"]["image_id"], pinned_a)
        self.assertEqual(result["pull_plan"]["cli_pull"], "never")
        self.assertFalse(result["drift"]["drift"])
        self.assertEqual(again["executed"]["rc"], 0)
        self.assertEqual(self.docker.running["alpha"]["mega2"], pinned_a)
        self.assertIn(str(self.root / "pinned-images-override.yml"), again["argv"])
        new_calls = self.docker.calls[before:]
        self.assertFalse(any(call[0] == "image" and call[1] == "tag" and call[-1].endswith(":latest") for call in new_calls))

    def test_dl104_profile_shrink_keeps_active_override(self):
        for service, repo in (
            ("megaui-next", "genedna/megaui"),
            ("website-db-init", "genedna/megaui-db-init"),
            ("views", "genedna/megaui-views"),
        ):
            self.docker.add_image(repo + "@sha256:" + self.digests[repo])
        expanded = self.plan("deploy", self.expanded_refs, accept_image_drift=True, tx_id="tx-expand-shrink")
        self.doc = expanded["manifest"]
        shrunk = dict(self.expanded_refs)
        shrunk.pop("postgres")
        result = self.plan("start", shrunk, accept_image_drift=True, tx_id="tx-shrink")
        self.assertNotIn("postgres", result["manifest"]["pinned_images"])
        self.assertIn("postgres", result["manifest"].get("inactive_pinned_images") or {})
        self.assertEqual(sorted(result["manifest"]["pinned_images"]), sorted(shrunk))
        self.assertEqual(result["pull_plan"]["cli_pull"], "never")
        self.assertTrue(result["pull_plan"]["pinned"])
        override = (self.root / "pinned-images-override.yml").read_text(encoding="utf-8")
        self.assertNotIn("mega2-active/alpha/postgres:current", override)
        self.assertIn("mega2-active/alpha/mega2:current", override)
        self.assertFalse(any("--pull" in call and "always" in call for call in self.docker.calls if call and call[0] == "compose"))

    def test_dl104_partial_retag_rolls_back_and_stale_writer_refuses(self):
        old_mega2 = self.docker.images[manifest.pinned_tag("alpha", "mega2")]["Id"]
        old_postgres = self.docker.images[manifest.pinned_tag("alpha", "postgres")]["Id"]
        mega_digest = hexid("digest-mega2-new")
        pg_digest = hexid("digest-postgres-new")
        self.registry.digests[("genedna/mega2", "v2")] = mega_digest
        self.registry.digests[("postgres", "19")] = pg_digest
        self.docker.add_image("genedna/mega2@sha256:" + mega_digest)
        self.docker.add_image("postgres@sha256:" + pg_digest)
        drifted = {"mega2": "genedna/mega2:v2", "postgres": "postgres:19"}
        self.docker.fail_tags.add(manifest.pinned_tag("alpha", "postgres"))
        before = manifest.load_manifest(manifest.manifest_path(self.root))
        with self.assertRaises(manifest.AuthorityError) as caught:
            self.plan("deploy", drifted, accept_image_drift=True, tx_id="tx-partial")
        self.assertEqual(caught.exception.code, "PIN_FAILED")
        self.assertEqual(self.docker.images[manifest.pinned_tag("alpha", "mega2")]["Id"], old_mega2)
        self.assertEqual(self.docker.images[manifest.pinned_tag("alpha", "postgres")]["Id"], old_postgres)
        after = manifest.load_manifest(manifest.manifest_path(self.root))
        self.assertEqual(after["authority_tx_id"], before["authority_tx_id"])
        self.assertEqual(after["pinned_images"]["mega2"]["image_id"], old_mega2)
        self.docker.fail_tags.clear()
        stale = json.loads(json.dumps(self.doc))
        views_refs = dict(self.image_refs)
        views_refs["views"] = "genedna/megaui-views:latest"
        self.docker.add_image("genedna/megaui-views@sha256:" + self.digests["genedna/megaui-views"])
        self.plan("deploy", views_refs, accept_image_drift=True, tx_id="tx-first-writer")
        with self.assertRaises(manifest.AuthorityError) as stale_caught:
            manifest.plan_pinned_entry(
                "deploy",
                "alpha",
                self.files,
                sorted(views_refs),
                views_refs,
                pull="always",
                authority_root=self.root,
                manifest_doc=stale,
                docker=self.docker,
                accept_image_drift=True,
                registry=self.registry,
                tx_id="tx-stale-writer",
            )
        self.assertEqual(stale_caught.exception.code, "AUTHORITY_CONFLICT")
        saved = manifest.load_manifest(manifest.manifest_path(self.root))
        self.assertIn("views", saved["pinned_images"])

    def test_dl104_download_pull_digest_first_pull_helper(self):
        digest_hex = self.digests["genedna/mega2"]
        digest_ref = "genedna/mega2@sha256:" + digest_hex
        image_id = self.docker.images[digest_ref]["Id"]
        observed = {"text": ""}

        def hook(args):
            if args[0] == "compose" and "pull" in args:
                candidate = [args[i + 1] for i, item in enumerate(args) if item == "-f"][-1]
                observed["text"] = Path(candidate).read_text(encoding="utf-8")

        self.docker.on_call = hook
        result = download_pull.digest_first_pull(
            "alpha",
            "mega2",
            "genedna/mega2:latest",
            digest_hex,
            docker=self.docker,
            authority_root=self.root,
            tx_id="tx-direct",
        )
        self.assertEqual(result["image_id"], image_id)
        self.assertEqual(result["current_tag"], manifest.pinned_tag("alpha", "mega2"))
        self.assertIn("image: " + digest_ref, observed["text"])
        self.assertFalse((self.root / "candidate-compose-tx-direct.yml").exists())
        self.assertEqual(self.docker.images[manifest.pinned_tag("alpha", "mega2")]["Id"], image_id)

    def test_dl104_ops_entry_accept_repins_before_compose(self):
        new_digest = hexid("digest-mega2-ops")
        self.registry.digests[("genedna/mega2", "v2")] = new_digest
        new_id = self.docker.add_image("genedna/mega2@sha256:" + new_digest)
        drifted = dict(self.image_refs)
        drifted["mega2"] = "genedna/mega2:v2"
        result = manifest.execute_ops_entry(
            "start",
            project="alpha",
            authority_root=self.root,
            image_refs=drifted,
            files=self.files,
            services=["mega2", "postgres"],
            pull="always",
            docker=self.docker,
            registry=self.registry,
            accept_image_drift=True,
            tx_id="tx-ops-accept",
        )
        self.assertEqual(result["manifest"]["pinned_images"]["mega2"]["image_id"], new_id)
        self.assertEqual(result["pull_plan"]["cli_pull"], "never")
        self.assertEqual(result["executed"]["rc"], 0)
        up_calls = [call for call in self.docker.calls if call and call[0] == "compose" and "up" in call]
        self.assertEqual(len(up_calls), 1)
        self.assertEqual(up_calls[0][up_calls[0].index("--pull") + 1], "never")
        self.assertEqual(self.docker.running["alpha"]["mega2"], new_id)

    def test_dl104_published_manifest_sync_pending_keeps_new_tags(self):
        new_digest = hexid("digest-mega2-pending")
        self.registry.digests[("genedna/mega2", "v2")] = new_digest
        new_id = self.docker.add_image("genedna/mega2@sha256:" + new_digest)
        refs = dict(self.image_refs, mega2="genedna/mega2:v2")

        def fail_manifest(path):
            published = manifest.load_manifest(manifest.manifest_path(self.root))
            if published["pinned_images"]["mega2"]["image_ref"] == refs["mega2"]:
                raise OSError("dir sync pending")

        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.repin_with_accept(
                "alpha",
                refs,
                ["mega2"],
                authority_root=self.root,
                manifest_doc=self.doc,
                docker=self.docker,
                registry=self.registry,
                platform="linux/arm64",
                fsync_parent=fail_manifest,
            )
        self.assertEqual(caught.exception.code, "MANIFEST_DIR_SYNC_PENDING")
        saved = manifest.load_manifest(manifest.manifest_path(self.root))
        self.assertEqual(saved["pinned_images"]["mega2"]["image_ref"], "genedna/mega2:v2")
        self.assertEqual(self.docker.images[manifest.pinned_tag("alpha", "mega2")]["Id"], new_id)
        self.assertTrue(manifest.manifest_sync_pending(manifest.manifest_path(self.root)))

    def test_dl104_pre_publication_failure_restores_previous_tags(self):
        old_id = self.docker.images[manifest.pinned_tag("alpha", "mega2")]["Id"]
        new_digest = hexid("digest-mega2-pre")
        self.registry.digests[("genedna/mega2", "v2")] = new_digest
        new_id = self.docker.add_image("genedna/mega2@sha256:" + new_digest)
        self.assertNotEqual(new_id, old_id)
        refs = dict(self.image_refs, mega2="genedna/mega2:v2")
        override_file = self.root / "pinned-images-override.yml"
        previous_override = override_file.read_bytes()
        before = manifest.load_manifest(manifest.manifest_path(self.root))
        real_write = manifest.write_pinned_override

        def failing_override(*args, **kwargs):
            # Fail after every tag write but before the manifest publication.
            raise manifest.AuthorityError("PIN_FAILED", "override write refused before publication")

        manifest.write_pinned_override = failing_override
        self.addCleanup(lambda: setattr(manifest, "write_pinned_override", real_write))
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.repin_with_accept(
                "alpha",
                refs,
                ["mega2"],
                authority_root=self.root,
                manifest_doc=self.doc,
                docker=self.docker,
                registry=self.registry,
                platform="linux/arm64",
            )
        self.assertEqual(caught.exception.code, "PIN_FAILED")
        saved = manifest.load_manifest(manifest.manifest_path(self.root))
        self.assertEqual(saved["authority_tx_id"], before["authority_tx_id"])
        self.assertEqual(saved["pinned_images"]["mega2"]["image_ref"], self.image_refs["mega2"])
        self.assertEqual(self.docker.images[manifest.pinned_tag("alpha", "mega2")]["Id"], old_id)
        self.assertEqual(override_file.read_bytes(), previous_override)
        # The rollback really ran: the new id was written and then compensated.
        self.assertTrue(
            any(
                call[:2] == ("image", "tag") and call[-1] == manifest.pinned_tag("alpha", "mega2")
                for call in self.docker.calls
            )
        )
        self.assertTrue(
            any(call[:2] == ("image", "tag") and call[2] == old_id for call in self.docker.calls)
        )

    def test_dl104_rollback_preserves_tag_written_by_another_writer(self):
        tag = manifest.pinned_tag("alpha", "views")
        self.assertNotIn(tag, self.docker.images)
        for service, repo in (
            ("megaui-next", "genedna/megaui"),
            ("website-db-init", "genedna/megaui-db-init"),
            ("views", "genedna/megaui-views"),
        ):
            self.docker.add_image(repo + "@sha256:" + self.digests[repo])
        other_id = hexid("other-writer")

        def hook(args):
            if args[0] == "compose" and "pull" in args:
                # An outside writer creates the tag; this transaction never wrote it.
                self.docker.add_image(tag, image_id=other_id)
                return 1, "", "pull failed"
            return None

        self.docker.on_call = hook
        with self.assertRaises(manifest.AuthorityError) as caught:
            self.plan("deploy", self.expanded_refs, accept_image_drift=True, tx_id="tx-other-writer")
        self.assertEqual(caught.exception.code, "REPIN_ROLLBACK_INCOMPLETE")
        message = str(caught.exception)
        self.assertIn("views", message)
        self.assertIn("changed outside this transaction", message)
        self.assertEqual(self.docker.images[tag]["Id"], other_id)
        self.assertFalse(any(call[:3] == ("image", "rm", "-f") and call[-1] == tag for call in self.docker.calls))
        self.assertFalse(any(call[:2] == ("image", "tag") and call[-1] == tag for call in self.docker.calls))

    def test_dl104_shrink_override_failure_restores_previous_override(self):
        for service, repo in (
            ("megaui-next", "genedna/megaui"),
            ("website-db-init", "genedna/megaui-db-init"),
            ("views", "genedna/megaui-views"),
        ):
            self.docker.add_image(repo + "@sha256:" + self.digests[repo])
        expanded = self.plan("deploy", self.expanded_refs, accept_image_drift=True, tx_id="tx-expand-ovr")
        override_file = self.root / "pinned-images-override.yml"
        previous = override_file.read_bytes()
        self.assertIn("mega2-active/alpha/postgres:current", previous.decode("utf-8"))
        shrunk = dict(self.expanded_refs)
        shrunk.pop("postgres")
        calls = {"n": 0}

        def fail_once(path):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("dir sync")

        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.repin_with_accept(
                "alpha",
                shrunk,
                [],
                authority_root=self.root,
                manifest_doc=expanded["manifest"],
                docker=self.docker,
                registry=self.registry,
                platform="linux/arm64",
                fsync_parent=fail_once,
            )
        self.assertEqual(caught.exception.code, "PIN_FAILED")
        self.assertEqual(override_file.read_bytes(), previous)
        saved = manifest.load_manifest(manifest.manifest_path(self.root))
        self.assertIn("postgres", saved["pinned_images"])

    def test_dl104_repin_stops_writing_after_ownership_loss(self):
        mega_digest = hexid("digest-mega2-own")
        pg_digest = hexid("digest-postgres-own")
        self.registry.digests[("genedna/mega2", "v2")] = mega_digest
        self.registry.digests[("postgres", "19")] = pg_digest
        self.docker.add_image("genedna/mega2@sha256:" + mega_digest)
        self.docker.add_image("postgres@sha256:" + pg_digest)
        mega_tag = manifest.pinned_tag("alpha", "mega2")
        pg_tag = manifest.pinned_tag("alpha", "postgres")
        state = {"lost": False}

        def guard():
            if state["lost"]:
                raise manifest.AuthorityError("LOCK_IDENTITY_MISMATCH", "lock ownership lost")

        def hook(args):
            if args[:2] == ("image", "tag") and args[-1] == mega_tag:
                state["lost"] = True
            return None

        self.docker.on_call = hook
        before = len(self.docker.calls)
        with self.assertRaises(manifest.AuthorityError) as caught:
            self.plan(
                "deploy",
                {"mega2": "genedna/mega2:v2", "postgres": "postgres:19"},
                accept_image_drift=True,
                tx_id="tx-own",
                ownership_guard=guard,
            )
        self.assertEqual(caught.exception.code, "REPIN_ROLLBACK_BLOCKED")
        after = self.docker.calls[before:]
        self.assertEqual([call[-1] for call in after if call[:2] == ("image", "tag")], [mega_tag])
        self.assertNotIn(pg_tag, [call[-1] for call in after if call[:2] == ("image", "tag")])
        self.assertFalse(any(call[:3] == ("image", "rm", "-f") for call in after))
        saved = manifest.load_manifest(manifest.manifest_path(self.root))
        self.assertEqual(saved["pinned_images"]["mega2"]["image_ref"], self.image_refs["mega2"])

    def test_dl104_redirected_tag_does_not_mask_missing_pinned_image(self):
        tag = manifest.pinned_tag("alpha", "mega2")
        self.docker.images[tag] = {"Id": hexid("tampered"), "RepoTags": [tag], "RepoDigests": []}
        digest_ref = "genedna/mega2@sha256:" + self.digests["genedna/mega2"]
        self.docker.images.pop(digest_ref, None)
        self.docker.images.pop(hexid("pin-mega2"), None)
        new_digest = hexid("digest-mega2-redirect-missing")
        self.registry.digests["genedna/mega2"] = new_digest
        self.docker.add_image("genedna/mega2@sha256:" + new_digest)
        with self.assertRaises(manifest.AuthorityError) as caught:
            self.plan("start", self.image_refs, accept_image_drift=True, tx_id="tx-redirect-missing")
        self.assertEqual(caught.exception.code, "PINNED_IMAGE_MISSING")
        self.assertEqual(self.registry.calls, [])
        self.assertEqual(self.docker.images[tag]["Id"], hexid("tampered"))

    def test_dl104_one_failed_rollback_inspect_does_not_suppress_other_restores(self):
        mega_tag = manifest.pinned_tag("alpha", "mega2")
        pg_tag = manifest.pinned_tag("alpha", "postgres")
        old_mega2 = self.docker.images[mega_tag]["Id"]
        old_postgres = self.docker.images[pg_tag]["Id"]
        mega_digest = hexid("digest-mega2-inspect")
        pg_digest = hexid("digest-postgres-inspect")
        self.registry.digests[("genedna/mega2", "v2")] = mega_digest
        self.registry.digests[("postgres", "19")] = pg_digest
        new_mega2 = self.docker.add_image("genedna/mega2@sha256:" + mega_digest)
        new_postgres = self.docker.add_image("postgres@sha256:" + pg_digest)
        real_write = manifest.write_pinned_override

        def failing_override(*args, **kwargs):
            raise manifest.AuthorityError("PIN_FAILED", "override write refused")

        manifest.write_pinned_override = failing_override
        self.addCleanup(lambda: setattr(manifest, "write_pinned_override", real_write))
        state = {"tagged": False, "failed": False}

        def hook(args):
            if args[:2] == ("image", "tag"):
                state["tagged"] = True
                return None
            if state["tagged"] and not state["failed"] and args == ("image", "inspect", mega_tag):
                state["failed"] = True
                return 1, "", "daemon unavailable"
            return None

        self.docker.on_call = hook
        with self.assertRaises(manifest.AuthorityError) as caught:
            self.plan(
                "deploy",
                {"mega2": "genedna/mega2:v2", "postgres": "postgres:19"},
                accept_image_drift=True,
                tx_id="tx-inspect",
            )
        self.assertEqual(caught.exception.code, "REPIN_ROLLBACK_INCOMPLETE")
        message = str(caught.exception)
        self.assertIn("mega2", message)
        self.assertNotIn("postgres", message)
        self.assertTrue(state["failed"])
        # The independent postgres restoration still ran.
        self.assertEqual(self.docker.images[pg_tag]["Id"], old_postgres)
        self.assertNotEqual(new_postgres, old_postgres)
        self.assertEqual(self.docker.images[mega_tag]["Id"], new_mega2)
        self.assertNotEqual(new_mega2, old_mega2)

    def test_dl104_rejected_owner_does_not_mutate_tags(self):
        before = list(self.docker.calls)
        old_id = self.docker.images[manifest.pinned_tag("alpha", "mega2")]["Id"]

        def reject():
            raise manifest.AuthorityError("LOCK_IDENTITY_MISMATCH", "lost")

        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.repin_with_accept(
                "alpha",
                dict(self.image_refs, mega2="genedna/mega2:v2"),
                ["mega2"],
                authority_root=self.root,
                manifest_doc=self.doc,
                docker=self.docker,
                registry=self.registry,
                platform="linux/arm64",
                ownership_guard=reject,
            )
        self.assertEqual(caught.exception.code, "LOCK_IDENTITY_MISMATCH")
        self.assertEqual(self.docker.calls[len(before):], [])
        self.assertEqual(self.docker.images[manifest.pinned_tag("alpha", "mega2")]["Id"], old_id)

    def test_dl104_incomplete_rollback_is_reported(self):
        old_mega2 = self.docker.images[manifest.pinned_tag("alpha", "mega2")]["Id"]
        self.registry.digests[("genedna/mega2", "v2")] = hexid("digest-mega2-rb")
        self.registry.digests[("postgres", "19")] = hexid("digest-postgres-rb")
        self.docker.add_image("genedna/mega2@sha256:" + self.registry.digests[("genedna/mega2", "v2")])
        self.docker.add_image("postgres@sha256:" + self.registry.digests[("postgres", "19")])
        self.docker.fail_tags.add(manifest.pinned_tag("alpha", "postgres"))
        tag = manifest.pinned_tag("alpha", "mega2")

        def restore_fails(args):
            if args == ("image", "tag", old_mega2, tag):
                return 1, "", "restore failed"
            return None

        self.docker.on_call = restore_fails
        with self.assertRaises(manifest.AuthorityError) as caught:
            self.plan(
                "deploy",
                {"mega2": "genedna/mega2:v2", "postgres": "postgres:19"},
                accept_image_drift=True,
                tx_id="tx-incomplete",
            )
        self.assertEqual(caught.exception.code, "REPIN_ROLLBACK_INCOMPLETE")
        self.assertIn("mega2", str(caught.exception))

    def test_dl104_ops_entry_passes_platform_and_ownership_guard(self):
        self.docker.platform = "linux/amd64"
        new_digest = hexid("digest-mega2-platform")
        self.registry.digests[("genedna/mega2", "v2")] = new_digest
        self.docker.add_image("genedna/mega2@sha256:" + new_digest)
        drifted = dict(self.image_refs)
        drifted["mega2"] = "genedna/mega2:v2"
        manifest.execute_ops_entry(
            "start",
            project="alpha",
            authority_root=self.root,
            image_refs=drifted,
            files=self.files,
            services=["mega2", "postgres"],
            pull="always",
            docker=self.docker,
            registry=self.registry,
            platform="linux/amd64",
            accept_image_drift=True,
            tx_id="tx-platform",
        )
        self.assertTrue(self.registry.calls)
        self.assertTrue(all(call[1] == "linux/amd64" for call in self.registry.calls))

        old_ref = manifest.load_manifest(manifest.manifest_path(self.root))["pinned_images"]["mega2"]["image_ref"]
        newer = hexid("digest-mega2-owner")
        self.registry.digests[("genedna/mega2", "v3")] = newer
        self.docker.add_image("genedna/mega2@sha256:" + newer)
        drifted = dict(self.image_refs)
        drifted["mega2"] = "genedna/mega2:v3"
        mega_tag = manifest.pinned_tag("alpha", "mega2")

        def lose_lock_after_tag(args):
            if args[:2] == ("image", "tag") and args[-1] == mega_tag:
                for container in self.docker.containers.values():
                    name = str(container.get("Name", "")).lstrip("/")
                    if name.startswith("mega2-lock-"):
                        container["Config"]["Labels"][manifest.LABEL_LOCK_TOKEN] = "0" * 64
            return None

        self.docker.on_call = lose_lock_after_tag
        before = len(self.docker.calls)
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.execute_ops_entry(
                "start",
                project="alpha",
                authority_root=self.root,
                image_refs=drifted,
                files=self.files,
                services=["mega2", "postgres"],
                pull="always",
                docker=self.docker,
                registry=self.registry,
                accept_image_drift=True,
                tx_id="tx-owner-ops",
            )
        self.assertIn(caught.exception.code, ("LOCK_IDENTITY_MISMATCH", "REPIN_ROLLBACK_BLOCKED"))
        saved = manifest.load_manifest(manifest.manifest_path(self.root))
        self.assertEqual(saved["pinned_images"]["mega2"]["image_ref"], old_ref)
        self.assertFalse(any(call and call[0] == "compose" and "up" in call for call in self.docker.calls[before:]))

    def test_dl104_rollback_removes_tag_that_was_absent(self):
        views_tag = manifest.pinned_tag("alpha", "views")
        self.assertNotIn(views_tag, self.docker.images)
        for service, repo in (
            ("megaui-next", "genedna/megaui"),
            ("website-db-init", "genedna/megaui-db-init"),
            ("views", "genedna/megaui-views"),
        ):
            self.docker.add_image(repo + "@sha256:" + self.digests[repo])
        # pin_services tags in sorted order; website-db-init is after views.
        self.docker.fail_tags.add(manifest.pinned_tag("alpha", "website-db-init"))
        with self.assertRaises(manifest.AuthorityError) as caught:
            self.plan("deploy", self.expanded_refs, accept_image_drift=True, tx_id="tx-absent-tag")
        self.assertEqual(caught.exception.code, "PIN_FAILED")
        self.assertTrue(any(call[:2] == ("image", "tag") and call[-1] == views_tag for call in self.docker.calls))
        self.assertNotIn(views_tag, self.docker.images)
        self.assertTrue(any(call[:3] == ("image", "rm", "-f") and call[-1] == views_tag for call in self.docker.calls))
        saved = manifest.load_manifest(manifest.manifest_path(self.root))
        self.assertNotIn("views", saved["pinned_images"])

    def test_dl104_apply_refuses_inconsistent_override_contents(self):
        override_file = self.root / "pinned-images-override.yml"
        # A stale override that no longer matches the still-published pin set.
        override_file.write_text(manifest.render_pinned_override("alpha", ["mega2"]), encoding="utf-8")
        with self.assertRaises(manifest.AuthorityError) as caught:
            self.plan("start", self.image_refs)
        self.assertEqual(caught.exception.code, "IMAGE_DRIFT_BLOCKED")
        self.assertIn("does not match the active pinned service set", str(caught.exception))
        self.assertFalse(any(call and call[0] == "compose" for call in self.docker.calls))
        self.assertFalse(any(len(call) > 1 and call[1] == "tag" for call in self.docker.calls))

    def test_dl104_rollback_reports_owned_tag_that_disappeared(self):
        mega_tag = manifest.pinned_tag("alpha", "mega2")
        pg_tag = manifest.pinned_tag("alpha", "postgres")
        old_mega2 = self.docker.images[mega_tag]["Id"]
        old_postgres = self.docker.images[pg_tag]["Id"]
        mega_digest = hexid("digest-mega2-gone")
        pg_digest = hexid("digest-postgres-gone")
        self.registry.digests[("genedna/mega2", "v2")] = mega_digest
        self.registry.digests[("postgres", "19")] = pg_digest
        self.docker.add_image("genedna/mega2@sha256:" + mega_digest)
        self.docker.add_image("postgres@sha256:" + pg_digest)
        real_write = manifest.write_pinned_override

        def failing_override(*args, **kwargs):
            raise manifest.AuthorityError("PIN_FAILED", "override write refused")

        manifest.write_pinned_override = failing_override
        self.addCleanup(lambda: setattr(manifest, "write_pinned_override", real_write))
        state = {"tagged": False, "removed": False}

        def hook(args):
            if args[:2] == ("image", "tag") and args[-1] == pg_tag:
                state["tagged"] = True
                return None
            if state["tagged"] and not state["removed"] and args == ("image", "inspect", pg_tag):
                # An outside actor removes the owned tag before compensation.
                state["removed"] = True
                self.docker.images.pop(pg_tag, None)
            return None

        self.docker.on_call = hook
        with self.assertRaises(manifest.AuthorityError) as caught:
            self.plan(
                "deploy",
                {"mega2": "genedna/mega2:v2", "postgres": "postgres:19"},
                accept_image_drift=True,
                tx_id="tx-gone",
            )
        self.assertEqual(caught.exception.code, "REPIN_ROLLBACK_INCOMPLETE")
        message = str(caught.exception)
        self.assertIn("postgres", message)
        self.assertIn("disappeared", message)
        self.assertTrue(state["removed"])
        self.assertNotIn(pg_tag, self.docker.images)
        self.assertEqual(self.docker.images[mega_tag]["Id"], old_mega2)
        self.assertFalse(
            any(
                call[:2] == ("image", "tag") and call[-1] == pg_tag and call[2] == old_postgres
                for call in self.docker.calls
            )
        )

    def test_dl104_repin_takes_pin_lock_when_unlocked(self):
        seen = {"locked": False}
        real_lock = manifest.pinned_images_lock

        def tracking(root):
            seen["locked"] = True
            return real_lock(root)

        manifest.pinned_images_lock = tracking
        self.addCleanup(lambda: setattr(manifest, "pinned_images_lock", real_lock))
        new_digest = hexid("digest-mega2-lock")
        self.registry.digests[("genedna/mega2", "v2")] = new_digest
        self.docker.add_image("genedna/mega2@sha256:" + new_digest)
        manifest.repin_with_accept(
            "alpha",
            dict(self.image_refs, mega2="genedna/mega2:v2"),
            ["mega2"],
            authority_root=self.root,
            manifest_doc=self.doc,
            docker=self.docker,
            registry=self.registry,
            platform="linux/arm64",
            already_locked=False,
        )
        self.assertTrue(seen["locked"])


class RealComposePullTests(unittest.TestCase):
    """Non-stub docker compose control experiment for CLI --pull downgrade."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        token = uuid.uuid4().hex[:12]
        self.project = "megaw4a" + token
        self.ref = "127.0.0.1:9/mega2-w4a-probe:" + token
        self.compose_file = self.base / "compose.yml"
        self.compose_file.write_text(
            "services:\n"
            "  probe:\n"
            "    image: " + self.ref + "\n"
            "    pull_policy: always\n"
            '    entrypoint: ["/bin/sh", "-c", "exit 0"]\n'
            "    command: []\n",
            encoding="utf-8",
        )
        payload = self.base / "payload.txt"
        payload.write_text("wave4a", encoding="utf-8")
        tar_path = self.base / "payload.tar"
        with tarfile.open(tar_path, "w") as archive:
            archive.add(payload, arcname="payload.txt")
        with open(tar_path, "rb") as handle:
            proc = subprocess.run(
                ["docker", "import", "-", self.ref], stdin=handle, capture_output=True, text=True
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.addCleanup(self.cleanup)

    def cleanup(self):
        down = subprocess.run(
            ["docker", "compose", "-p", self.project, "-f", str(self.compose_file), "down", "-v"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(down.returncode, 0, down.stderr)
        removed = subprocess.run(["docker", "image", "rm", "-f", self.ref], capture_output=True, text=True)
        self.assertEqual(removed.returncode, 0, removed.stderr)

    def base_argv(self, project):
        return [
            "compose",
            "-p",
            project,
            "-f",
            str(self.compose_file),
            "up",
            "--no-start",
            "--pull",
            "always",
            "probe",
        ]

    def test_dl104_real_compose_pull_never_suppresses_pull_policy_always(self):
        argv = compose_gen.apply_cli_pull_override(self.base_argv(self.project), "always", pinned=True)
        self.assertEqual(argv[argv.index("--pull") + 1], "never")
        self.assertEqual(compose_gen.effective_pull_policy("always", pinned=True), "never")
        proc = subprocess.run(["docker", *argv], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        combined = (proc.stdout + proc.stderr).lower()
        self.assertNotIn("pulling", combined)
        inspect = subprocess.run(
            [
                "docker",
                "compose",
                "-p",
                self.project,
                "-f",
                str(self.compose_file),
                "ps",
                "-a",
                "--format",
                "{{.Name}} {{.Image}}",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(inspect.returncode, 0, inspect.stderr)
        self.assertIn(self.project + "-probe-1", inspect.stdout)
        self.assertIn(self.ref, inspect.stdout)

    def test_dl104_real_compose_control_pull_always_triggers_pull(self):
        control_project = self.project + "c"

        def stop_control():
            down = subprocess.run(
                ["docker", "compose", "-p", control_project, "-f", str(self.compose_file), "down", "-v"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(down.returncode, 0, down.stderr)

        self.addCleanup(stop_control)
        argv = compose_gen.apply_cli_pull_override(self.base_argv(control_project), "always", pinned=False)
        self.assertEqual(argv[argv.index("--pull") + 1], "always")
        proc = subprocess.run(["docker", *argv], capture_output=True, text=True)
        combined = (proc.stdout + proc.stderr).lower()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("pulling", combined)
        self.assertTrue("connection refused" in combined or "error" in combined)
        inspect = subprocess.run(
            [
                "docker",
                "compose",
                "-p",
                control_project,
                "-f",
                str(self.compose_file),
                "ps",
                "-a",
                "--format",
                "{{.Name}}",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(inspect.returncode, 0, inspect.stderr)
        self.assertNotIn(control_project + "-probe-1", inspect.stdout)


DOCKER_SHIM = r'''#!/usr/bin/env python3
import hashlib, json, os, sys
from pathlib import Path

state_path = Path(os.environ["DL104_DOCKER_STATE"])
log_path = Path(os.environ["DL104_DOCKER_LOG"])
args = sys.argv[1:]
log_path.parent.mkdir(parents=True, exist_ok=True)
with log_path.open("a", encoding="utf-8") as handle:
    handle.write(json.dumps(args) + "\n")
state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {
    "images": {}, "manifests": {}, "containers": {}, "volumes": {}, "platform": "linux/arm64", "counter": 0
}

def save():
    state_path.write_text(json.dumps(state), encoding="utf-8")

def next_id():
    state["counter"] = int(state.get("counter") or 0) + 1
    return hashlib.sha256(("shim-%d" % state["counter"]).encode("utf-8")).hexdigest()

def find_image(ref):
    images = state["images"]
    if ref in images:
        return images[ref]
    bare = ref.split(":", 1)[1] if ref.startswith("sha256:") else ref
    for image in images.values():
        image_id = image["Id"]
        image_bare = image_id.split(":", 1)[1] if str(image_id).startswith("sha256:") else image_id
        if image_id == ref or image_bare == bare or ref in image.get("RepoTags", []) or ref in image.get("RepoDigests", []):
            return image
    return None

def find_container(ref):
    containers = state.setdefault("containers", {})
    if ref in containers:
        return containers[ref]
    for container in containers.values():
        if str(container.get("Name", "")).lstrip("/") == ref:
            return container
    return None

if args and args[0] == "version":
    sys.stdout.write(str(state.get("platform") or "") + "\n")
    sys.exit(0)
if args[:2] == ["manifest", "inspect"] or (len(args) >= 3 and args[0] == "manifest" and args[1] == "inspect"):
    ref = args[-1]
    payload = state["manifests"].get(ref)
    if payload is None:
        sys.stderr.write("manifest unknown\n")
        sys.exit(1)
    sys.stdout.write(json.dumps(payload))
    sys.exit(0)
if args and args[0] == "inspect":
    typed = len(args) >= 4 and args[1] == "--type" and args[2] == "container"
    ref = args[-1]
    container = find_container(ref)
    if container is not None:
        sys.stdout.write(json.dumps([container]))
        sys.exit(0)
    if not typed and ref in state.get("volumes", {}):
        sys.stdout.write(json.dumps([state["volumes"][ref]]))
        sys.exit(0)
    sys.stderr.write(("No such container: " if typed else "No such object: ") + ref + "\n")
    sys.exit(1)
if args[:3] == ["volume", "ls", "--filter"] and args[4:] == ["--format", "{{.Name}}"]:
    label, value = args[3].removeprefix("label=").split("=", 1)
    for name, volume in state.get("volumes", {}).items():
        if (volume.get("Labels") or {}).get(label) == value:
            print(name)
    sys.exit(0)
if args[:2] == ["volume", "inspect"]:
    volume = state.get("volumes", {}).get(args[2])
    if volume is None:
        sys.stderr.write("No such volume: " + args[2] + "\n")
        sys.exit(1)
    sys.stdout.write(json.dumps([volume]))
    sys.exit(0)
if args[:2] == ["image", "inspect"]:
    image = find_image(args[2])
    if image is None:
        sys.stderr.write("No such image: " + args[2] + "\n")
        sys.exit(1)
    sys.stdout.write(json.dumps([image]))
    sys.exit(0)
if args[:2] == ["image", "tag"]:
    image = find_image(args[2])
    if image is None:
        sys.stderr.write("No such image\n")
        sys.exit(1)
    tagged = dict(image)
    tagged["RepoTags"] = [args[3]]
    state["images"][args[3]] = tagged
    save()
    sys.exit(0)
if args[:2] == ["image", "rm"]:
    state["images"].pop(args[-1], None)
    save()
    sys.exit(0)
if args and args[0] == "images":
    refs = []
    for image in state["images"].values():
        refs.extend(image.get("RepoTags", []))
    sys.stdout.write("\n".join(refs) + ("\n" if refs else ""))
    sys.exit(0)
if args and args[0] == "ps":
    sys.exit(0)
if args and args[0] == "run":
    if "--rm" in args:
        sys.exit(0)
    name = args[args.index("--name") + 1]
    labels = {}
    for index, item in enumerate(args):
        if item == "--label":
            key, _, value = args[index + 1].partition("=")
            labels[key] = value
    image = args[args.index("--entrypoint") + 2]
    mounts = []
    if "--mount" in args:
        spec = args[args.index("--mount") + 1]
        fields = dict(part.split("=", 1) if "=" in part else (part, "") for part in spec.split(","))
        if fields.get("type") == "volume":
            mounts.append({"Type": "volume", "Name": fields.get("source", ""), "Destination": fields.get("target", ""), "RW": False})
    cid = next_id()
    state.setdefault("containers", {})[cid] = {
        "Id": cid,
        "Name": "/" + name,
        "Image": image,
        "Config": {"Image": image, "Labels": labels},
        "State": {"Running": True},
        "HostConfig": {"RestartPolicy": {"Name": "always"}},
        "Mounts": mounts,
    }
    save()
    sys.stdout.write(cid + "\n")
    sys.exit(0)
if args and args[0] == "rm":
    container = find_container(args[-1])
    if container is None:
        sys.stderr.write("No such container\n")
        sys.exit(1)
    state["containers"].pop(container["Id"], None)
    save()
    sys.exit(0)
if args and args[0] == "compose" and "pull" in args:
    refs = []
    for index, token in enumerate(args):
        if token == "-f" and index + 1 < len(args):
            text = Path(args[index + 1]).read_text(encoding="utf-8")
            for line in text.splitlines():
                stripped = line.strip()
                if stripped.startswith("image:") and "@sha256:" in stripped:
                    refs.append(stripped.split("image:", 1)[1].strip())
    for token in refs:
        image_id = hashlib.sha256(token.encode("utf-8")).hexdigest()
        state["images"][token] = {"Id": image_id, "Os": "linux", "Architecture": state["platform"].split("/")[1], "RepoTags": [], "RepoDigests": [token]}
    save()
    sys.exit(0)
if args and args[0] == "compose":
    sys.exit(0)
sys.stderr.write("unsupported docker argv: " + " ".join(args) + "\n")
sys.exit(1)
'''


class ShellEntryPointTests(unittest.TestCase):
    """The registered operations entry re-pins when drift is accepted."""

    def test_dl104_shell_entry_point_dispatches(self):
        sh = CARD / "scripts" / "deploy_local" / "sh_40_ops.sh"
        proc = subprocess.run(["bash", str(sh), "manifest", "version"], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["schema_version"], 1)
        refused = subprocess.run(["bash", str(sh), "authority", "bogus"], capture_output=True, text=True)
        self.assertEqual(refused.returncode, 2, refused.stderr)
        self.assertIn("usage:", refused.stderr)
        with tempfile.TemporaryDirectory() as root:
            checked = subprocess.run(
                [
                    "bash",
                    str(sh),
                    "image-check",
                    "--authority-root",
                    root,
                    "--project",
                    "alpha",
                    "--config-refs",
                    "{}",
                ],
                capture_output=True,
                text=True,
            )
        self.assertEqual(checked.returncode, 3, checked.stderr)
        self.assertEqual(json.loads(checked.stdout)["error"]["code"], "AUTHORITY_CONFLICT")

    def test_dl104_bundle_accept_repins_before_start(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        root = base / "secrets" / "alpha"
        root.mkdir(parents=True)
        bindir = base / "bin"
        bindir.mkdir()
        shim = bindir / "docker"
        shim.write_text(DOCKER_SHIM, encoding="utf-8")
        shim.chmod(0o755)
        old_digest = hexid("bundle-old")
        new_digest = hexid("bundle-new")
        old_id = hexid("bundle-old-id")
        pg_digest = hexid("bundle-pg")
        pg_id = hexid("bundle-pg-id")
        tag = "mega2-active/alpha/mega2:current"
        pg_tag = "mega2-active/alpha/postgres:current"
        state = base / "docker-state.json"
        log = base / "docker-log.jsonl"
        local_auth = base / "local-auth"
        local_auth.mkdir()
        labels = {
            "com.mega2.deployment_id": "dep-bundle",
            "com.mega2.authority_root": str(root),
            "com.mega2.project": "alpha",
            "com.mega2.authority_schema": "1",
        }
        auth_id = hexid("auth-alpha")
        state.write_text(
            json.dumps(
                {
                    "images": {
                        "nginx:stable-alpine": {
                            "Id": hexid("nginx-image"),
                            "RepoTags": ["nginx:stable-alpine"],
                            "RepoDigests": [],
                        },
                        tag: {"Id": old_id, "RepoTags": [tag], "RepoDigests": ["genedna/mega2@sha256:" + old_digest]},
                        old_id: {"Id": old_id, "RepoTags": [tag], "RepoDigests": ["genedna/mega2@sha256:" + old_digest]},
                        pg_tag: {"Id": pg_id, "RepoTags": [pg_tag], "RepoDigests": ["postgres@sha256:" + pg_digest]},
                        pg_id: {"Id": pg_id, "RepoTags": [pg_tag], "RepoDigests": ["postgres@sha256:" + pg_digest]},
                    },
                    "manifests": {
                        "genedna/mega2:v2": {
                            "Descriptor": {
                                "digest": "sha256:" + new_digest,
                                "platform": {"os": "linux", "architecture": "arm64"},
                            }
                        }
                    },
                    "containers": {
                        auth_id: {
                            "Id": auth_id,
                            "Name": "/mega2-auth-alpha",
                            "Image": "nginx:stable-alpine",
                            "Config": {"Image": "nginx:stable-alpine", "Labels": labels},
                            "State": {"Running": True},
                            "HostConfig": {"RestartPolicy": {"Name": "always"}},
                            "Mounts": [{
                                "Type": "volume",
                                "Name": "mega2-auth-alpha",
                                "Destination": "/var/run/mega2-authority-pin",
                                "RW": False,
                            }],
                        }
                    },
                    "volumes": {"mega2-auth-alpha": {"Name": "mega2-auth-alpha", "Labels": labels}},
                    "platform": "linux/arm64",
                    "counter": 0,
                }
            ),
            encoding="utf-8",
        )
        doc = manifest.new_manifest("dep-bundle", "alpha", str(root), now="2026-01-01T00:00:00Z")
        doc["pinned_images"] = {
            "mega2": {
                "image_ref": "genedna/mega2:latest",
                "image_id": old_id,
                "digest": "sha256:" + old_digest,
                "digest_ref": "genedna/mega2@sha256:" + old_digest,
                "repo_digests": ["genedna/mega2@sha256:" + old_digest],
                "current_tag": tag,
            },
            "postgres": {
                "image_ref": "postgres:18.7-alpine3.24",
                "image_id": pg_id,
                "digest": "sha256:" + pg_digest,
                "digest_ref": "postgres@sha256:" + pg_digest,
                "repo_digests": ["postgres@sha256:" + pg_digest],
                "current_tag": pg_tag,
            },
        }
        manifest.sync_manifest_durable(manifest.manifest_path(root), doc, fsync_parent=lambda path: None)
        (root / "pinned-images-override.yml").write_text(
            manifest.render_pinned_override("alpha", ["mega2", "postgres"]), encoding="utf-8"
        )
        record_dir = local_auth / "alpha"
        record_dir.mkdir()
        record = record_dir / ".mega2-authority.json"
        record.write_text(
            json.dumps(
                {
                    "deployment_id": "dep-bundle",
                    "project": "alpha",
                    "authority_root": str(root),
                    "pin_volume": "mega2-auth-alpha",
                    "pin_mount": "/var/run/mega2-authority-pin",
                    "readonly": True,
                    "compose_reference": "mega2-auth-alpha:/var/run/mega2-authority-pin:ro",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        os.chmod(record, 0o600)
        compose = base / "stack.yml"
        compose.write_text("services:\n  mega2:\n    image: genedna/mega2:latest\n", encoding="utf-8")
        env = os.environ.copy()
        env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
        env["DL104_DOCKER_STATE"] = str(state)
        env["DL104_DOCKER_LOG"] = str(log)
        env["MEGA2_LOCAL_AUTHORITY_DIR"] = str(local_auth)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        proc = subprocess.run(
            [
                "bash",
                str(CARD / "deploy-local.sh"),
                "manifest",
                "start",
                "--authority-root",
                str(root),
                "--project",
                "alpha",
                "--config-refs",
                json.dumps({"mega2": "genedna/mega2:v2", "postgres": "postgres:18.7-alpine3.24"}),
                "--compose-file",
                str(compose),
                "--pull",
                "always",
                "--accept-image-drift",
            ],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["cli_pull"], "never")
        saved = manifest.load_manifest(manifest.manifest_path(root))
        self.assertEqual(saved["pinned_images"]["mega2"]["image_ref"], "genedna/mega2:v2")
        self.assertEqual(saved["pinned_images"]["mega2"]["digest"], "sha256:" + new_digest)
        calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertTrue(any(call and call[0] == "manifest" for call in calls))
        self.assertTrue(any(call and call[0] == "compose" and "up" in call for call in calls))
        self.assertFalse(any(call[:2] == ["image", "tag"] and str(call[-1]).endswith(":latest") for call in calls))


class BundleRefusalTests(unittest.TestCase):
    """AC3/AC5 refusals must hold through the registered `manifest start` entry."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.root = base / "secrets" / "alpha"
        self.root.mkdir(parents=True)
        self.bindir = base / "bin"
        self.bindir.mkdir()
        shim = self.bindir / "docker"
        shim.write_text(DOCKER_SHIM, encoding="utf-8")
        shim.chmod(0o755)
        self.old_digest = hexid("refuse-old")
        self.old_id = hexid("refuse-old-id")
        self.pg_digest = hexid("refuse-pg")
        self.pg_id = hexid("refuse-pg-id")
        self.tag = "mega2-active/alpha/mega2:current"
        self.pg_tag = "mega2-active/alpha/postgres:current"
        self.state = base / "docker-state.json"
        self.log = base / "docker-log.jsonl"
        self.local_auth = base / "local-auth"
        self.local_auth.mkdir()
        labels = {
            "com.mega2.deployment_id": "dep-refuse",
            "com.mega2.authority_root": str(self.root),
            "com.mega2.project": "alpha",
            "com.mega2.authority_schema": "1",
        }
        auth_id = hexid("auth-alpha")
        self.state.write_text(
            json.dumps(
                {
                    "images": {
                        "nginx:stable-alpine": {
                            "Id": hexid("nginx-image"),
                            "RepoTags": ["nginx:stable-alpine"],
                            "RepoDigests": [],
                        },
                        self.tag: {
                            "Id": self.old_id,
                            "RepoTags": [self.tag],
                            "RepoDigests": ["genedna/mega2@sha256:" + self.old_digest],
                        },
                        self.old_id: {
                            "Id": self.old_id,
                            "RepoTags": [self.tag],
                            "RepoDigests": ["genedna/mega2@sha256:" + self.old_digest],
                        },
                        self.pg_tag: {
                            "Id": self.pg_id,
                            "RepoTags": [self.pg_tag],
                            "RepoDigests": ["postgres@sha256:" + self.pg_digest],
                        },
                        self.pg_id: {
                            "Id": self.pg_id,
                            "RepoTags": [self.pg_tag],
                            "RepoDigests": ["postgres@sha256:" + self.pg_digest],
                        },
                    },
                    "manifests": {},
                    "containers": {
                        auth_id: {
                            "Id": auth_id,
                            "Name": "/mega2-auth-alpha",
                            "Image": "nginx:stable-alpine",
                            "Config": {"Image": "nginx:stable-alpine", "Labels": labels},
                            "State": {"Running": True},
                            "HostConfig": {"RestartPolicy": {"Name": "always"}},
                            "Mounts": [{
                                "Type": "volume",
                                "Name": "mega2-auth-alpha",
                                "Destination": "/var/run/mega2-authority-pin",
                                "RW": False,
                            }],
                        }
                    },
                    "volumes": {"mega2-auth-alpha": {"Name": "mega2-auth-alpha", "Labels": labels}},
                    "platform": "linux/arm64",
                    "counter": 0,
                }
            ),
            encoding="utf-8",
        )
        doc = manifest.new_manifest("dep-refuse", "alpha", str(self.root), now="2026-01-01T00:00:00Z")
        doc["pinned_images"] = {
            "mega2": {
                "image_ref": "genedna/mega2:latest",
                "image_id": self.old_id,
                "digest": "sha256:" + self.old_digest,
                "digest_ref": "genedna/mega2@sha256:" + self.old_digest,
                "repo_digests": ["genedna/mega2@sha256:" + self.old_digest],
                "current_tag": self.tag,
            },
            "postgres": {
                "image_ref": "postgres:18.7-alpine3.24",
                "image_id": self.pg_id,
                "digest": "sha256:" + self.pg_digest,
                "digest_ref": "postgres@sha256:" + self.pg_digest,
                "repo_digests": ["postgres@sha256:" + self.pg_digest],
                "current_tag": self.pg_tag,
            },
        }
        manifest.sync_manifest_durable(manifest.manifest_path(self.root), doc, fsync_parent=lambda path: None)
        (self.root / "pinned-images-override.yml").write_text(
            manifest.render_pinned_override("alpha", ["mega2", "postgres"]), encoding="utf-8"
        )
        record_dir = self.local_auth / "alpha"
        record_dir.mkdir()
        record = record_dir / ".mega2-authority.json"
        record.write_text(
            json.dumps(
                {
                    "deployment_id": "dep-refuse",
                    "project": "alpha",
                    "authority_root": str(self.root),
                    "pin_volume": "mega2-auth-alpha",
                    "pin_mount": "/var/run/mega2-authority-pin",
                    "readonly": True,
                    "compose_reference": "mega2-auth-alpha:/var/run/mega2-authority-pin:ro",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        os.chmod(record, 0o600)
        self.compose = base / "stack.yml"
        self.compose.write_text("services:\n  mega2:\n    image: genedna/mega2:latest\n", encoding="utf-8")

    def env(self):
        env = os.environ.copy()
        env["PATH"] = str(self.bindir) + os.pathsep + env.get("PATH", "")
        env["DL104_DOCKER_STATE"] = str(self.state)
        env["DL104_DOCKER_LOG"] = str(self.log)
        env["MEGA2_LOCAL_AUTHORITY_DIR"] = str(self.local_auth)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return env

    def calls(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def run_start(self, refs):
        return subprocess.run(
            [
                "bash",
                str(CARD / "deploy-local.sh"),
                "manifest",
                "start",
                "--authority-root",
                str(self.root),
                "--project",
                "alpha",
                "--config-refs",
                json.dumps(refs),
                "--compose-file",
                str(self.compose),
                "--pull",
                "always",
            ],
            capture_output=True,
            text=True,
            env=self.env(),
        )

    def assert_no_mutation(self, calls):
        self.assertEqual([call for call in calls if call and call[0] in ("run", "rm")], [])
        self.assertFalse(any(call and call[0] == "compose" for call in calls))
        self.assertFalse(any(len(call) > 1 and call[1] == "tag" for call in calls))

    def test_dl104_bundle_start_refuses_unpinned_service_before_lock(self):
        proc = self.run_start(
            {
                "mega2": "genedna/mega2:latest",
                "postgres": "postgres:18.7-alpine3.24",
                "views": "genedna/megaui-views:latest",
            }
        )
        self.assertEqual(proc.returncode, 3, proc.stderr + proc.stdout)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["error"]["code"], "UNPINNED_SERVICE_DRIFT")
        self.assertIn("views", payload["error"]["message"])
        self.assert_no_mutation(self.calls())

    def test_dl104_bundle_start_refuses_redirected_current_before_lock(self):
        state = json.loads(self.state.read_text(encoding="utf-8"))
        state["images"][self.tag] = {
            "Id": hexid("refuse-tampered"),
            "RepoTags": [self.tag],
            "RepoDigests": [],
        }
        self.state.write_text(json.dumps(state), encoding="utf-8")
        proc = self.run_start({"mega2": "genedna/mega2:latest", "postgres": "postgres:18.7-alpine3.24"})
        self.assertEqual(proc.returncode, 3, proc.stderr + proc.stdout)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["error"]["code"], "IMAGE_DRIFT_BLOCKED")
        self.assertIn("--accept-image-drift", payload["error"]["message"])
        self.assert_no_mutation(self.calls())


if __name__ == "__main__":
    unittest.main()
