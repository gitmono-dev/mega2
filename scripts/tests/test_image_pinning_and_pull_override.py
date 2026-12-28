"""DL-87 tests: digest-first pinning, :current tags and --pull never downgrade."""

import copy
import fcntl
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

CARD = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(CARD / "scripts"))
from deploy_local.py import compose_gen, download_pull, manifest


def hexid(seed):
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


class FakeDocker:
    def __init__(self):
        self.calls = []
        self.containers = {}
        self.volumes = {}
        self.images = {}
        self.manifests = {}
        self.raw_manifests = {}
        self.shell = {}
        self.on_call = None
        self.counter = 0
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
            if container["Name"].lstrip("/") == ref:
                return container
        return None

    def find_image(self, ref):
        if ref in self.images:
            return self.images[ref]
        for image in self.images.values():
            if image["Id"] == ref or _bare_id(image["Id"]) == _bare_id(ref):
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
        if head == "manifest" and len(args) >= 3 and args[1] == "inspect":
            ref = args[-1]
            payload = self.manifests.get(ref)
            if payload is None:
                return 1, "", "Error: manifest unknown: " + ref
            return 0, json.dumps(payload), ""
        if head == "buildx" and len(args) >= 4 and args[1] == "imagetools" and args[2] == "inspect":
            ref = args[-1]
            raw = self.raw_manifests.get(ref)
            if raw is None:
                return 1, "", "raw manifest unavailable"
            return 0, raw, ""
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
            labels = {}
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
                pull_at = args.index("pull")
                index = pull_at + 1
                while index < len(args):
                    token = args[index]
                    if token in ("--dry-run", "--ignore-buildable", "--ignore-pull-failures",
                                 "--include-deps", "--quiet", "-q"):
                        index += 1
                        continue
                    if token == "--policy" or token.startswith("--policy="):
                        index += 2 if token == "--policy" else 1
                        continue
                    if token.startswith("-"):
                        return 1, "", "unknown flag: " + token
                    index += 1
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
            if "up" in args and self.up_rc:
                return self.up_rc, "", self.up_err or "compose up failed"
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
            fields = {}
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


def _bare_id(value):
    text = str(value or "")
    if text.startswith("sha256:"):
        return text.split(":", 1)[1]
    return text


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


def tag_mutations(calls, shared_refs):
    violations = []
    for args in calls:
        if not args:
            continue
        if args[0] == "image" and len(args) >= 2 and args[1] == "tag":
            destination = args[-1]
            if destination in shared_refs or destination.endswith(":latest"):
                violations.append(args)
        if args[0] == "image" and len(args) >= 2 and args[1] == "pull":
            if args[2] in shared_refs or args[2].endswith(":latest"):
                violations.append(args)
        if args[0] == "compose" and "pull" in args:
            if not any("candidate-compose-" in item for item in args):
                violations.append(args)
        if args[0] == "compose" and "up" in args and "--pull" in args:
            policy = args[args.index("--pull") + 1]
            if policy != "never" and any(item.endswith(":latest") or item in shared_refs for item in args):
                violations.append(args)
    return violations


def pin_mutations(calls):
    bad = []
    for args in calls:
        if not args:
            continue
        if args[0] == "compose" and ("pull" in args or "up" in args):
            bad.append(args)
        elif args[0] == "image" and len(args) > 1 and args[1] in ("tag", "pull"):
            bad.append(args)
    return bad


class PinningTests(unittest.TestCase):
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
        self.digests = {
            "genedna/mega2": hexid("digest-mega2"),
            "postgres": hexid("digest-postgres"),
        }
        self.registry = FakeRegistry(self.digests)
        self.image_refs = {
            "mega2": "genedna/mega2:latest",
            "postgres": "postgres:18.7-alpine3.24",
        }

    def _restore_local_auth(self):
        if self._prev_local_auth is None:
            os.environ.pop("MEGA2_LOCAL_AUTHORITY_DIR", None)
        else:
            os.environ["MEGA2_LOCAL_AUTHORITY_DIR"] = self._prev_local_auth

    def base_manifest(self, pinned=None, state="clean"):
        doc = manifest.new_manifest("dep-1", "alpha", str(self.root), now="2026-01-01T00:00:00Z")
        doc["challenge_state"] = state
        if pinned is not None:
            doc["pinned_images"] = pinned
        return manifest.sync_manifest_durable(
            manifest.manifest_path(self.root), doc, fsync_parent=lambda path: None
        )

    def ready_authority(self, state="clean"):
        doc = self.base_manifest(state=state)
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
        return doc

    def pinned_state(self):
        ids = {"mega2": hexid("pin-mega2"), "postgres": hexid("pin-postgres")}
        pinned = {}
        for service, ref in self.image_refs.items():
            image_id = ids[service]
            repo = download_pull.repository(ref)
            digest_ref = f"{repo}@sha256:{self.digests[repo]}"
            pinned[service] = {
                "image_ref": ref,
                "image_id": image_id,
                "digest": "sha256:" + self.digests[repo],
                "digest_ref": digest_ref,
                "repo_digests": [digest_ref],
                "current_tag": manifest.pinned_tag("alpha", service),
            }
            self.docker.images[image_id] = {"Id": image_id, "RepoTags": [], "RepoDigests": [digest_ref]}
            tag = manifest.pinned_tag("alpha", service)
            self.docker.images[tag] = {"Id": image_id, "RepoTags": [tag], "RepoDigests": [digest_ref]}
        return manifest.sync_manifest_durable(
            manifest.manifest_path(self.root),
            self.base_manifest(pinned=pinned),
            fsync_parent=lambda path: None,
        )

    def test_dl87_first_deploy_digest_first_candidate_pull(self):
        doc = self.base_manifest()
        digest_images = {
            "genedna/mega2": self.docker.add_image("genedna/mega2@" + "sha256:" + self.digests["genedna/mega2"]),
            "postgres": self.docker.add_image("postgres@" + "sha256:" + self.digests["postgres"]),
        }
        observed = {"candidate_text": ""}

        def hook(args):
            if args[0] == "compose" and "pull" in args:
                candidate = [args[i + 1] for i, item in enumerate(args) if item == "-f"][-1]
                observed["candidate_text"] = Path(candidate).read_text(encoding="utf-8")

        self.docker.on_call = hook
        result = manifest.prepare_first_deploy_pins(
            self.image_refs,
            project="alpha",
            authority_root=self.root,
            manifest_doc=doc,
            docker=self.docker,
            registry=self.registry,
            platform="linux/arm64",
            policy="always",
            tx_id="tx-1",
            now="2026-01-01T00:01:00Z",
        )
        self.assertEqual(
            sorted((repo, tag) for repo, _platform, tag in self.registry.calls),
            [("genedna/mega2", "latest"), ("postgres", "18.7-alpine3.24")],
        )
        text = observed["candidate_text"]
        self.assertIn("image: genedna/mega2@sha256:" + self.digests["genedna/mega2"], text)
        self.assertIn("image: postgres@sha256:" + self.digests["postgres"], text)
        self.assertIn("pull_policy: missing", text)
        self.assertIn("platform: linux/arm64", text)
        pull_calls = [call for call in self.docker.calls if call[0] == "compose" and "pull" in call]
        self.assertEqual(len(pull_calls), 1)
        argv = pull_calls[0]
        self.assertIn("candidate-compose-tx-1.yml", " ".join(argv))
        self.assertIn("pull", argv)
        self.assertNotIn("--platform", argv)
        self.assertEqual(argv[-2:], ("mega2", "postgres"))
        candidate = self.root / "candidate-compose-tx-1.yml"
        self.assertFalse(candidate.exists())
        self.assertEqual(result["manifest"]["authority_tx_id"], 2)
        self.assertEqual(result["manifest"]["pinned_images"]["mega2"]["image_id"], digest_images["genedna/mega2"])
        self.assertEqual(result["manifest"]["pinned_images"]["postgres"]["image_id"], digest_images["postgres"])
        override = self.root / "pinned-images-override.yml"
        self.assertTrue(override.exists())
        self.assertEqual(stat.S_IMODE(override.stat().st_mode), 0o600)
        override_text = override.read_text(encoding="utf-8")
        self.assertIn("image: mega2-active/alpha/mega2:current", override_text)
        self.assertIn("image: mega2-active/alpha/postgres:current", override_text)
        self.assertEqual(override_text.count("pull_policy: never"), 2)
        self.assertEqual(
            self.docker.images["mega2-active/alpha/mega2:current"]["Id"], digest_images["genedna/mega2"]
        )

    def test_dl87_policy_missing_uses_local_safe_target(self):
        doc = self.base_manifest()
        local_id = self.docker.add_image(
            "genedna/mega2:latest",
            image_id=hexid("local-mega2"),
            repo_digests=["genedna/mega2@sha256:" + hexid("local-digest")],
        )
        self.registry.digests.pop("genedna/mega2", None)
        result = manifest.prepare_first_deploy_pins(
            {"mega2": "genedna/mega2:latest"},
            project="alpha",
            authority_root=self.root,
            manifest_doc=doc,
            docker=self.docker,
            registry=self.registry,
            policy="missing",
            tx_id="tx-local",
            now="2026-01-01T00:01:00Z",
        )
        self.assertEqual(self.registry.calls, [])
        self.assertEqual(result["pinned"]["mega2"]["image_id"], local_id)
        self.assertEqual(result["pinned"]["mega2"]["digest"], "sha256:" + hexid("local-digest"))
        self.assertFalse(any(call[0] == "compose" for call in self.docker.calls))
        self.assertEqual(self.docker.images["mega2-active/alpha/mega2:current"]["Id"], local_id)

    def test_dl87_policy_always_queries_remote_digest(self):
        doc = self.base_manifest()
        self.docker.add_image(
            "genedna/mega2:latest",
            image_id=hexid("local-mega2"),
            repo_digests=["genedna/mega2@sha256:" + hexid("local-digest")],
        )
        remote_id = self.docker.add_image("genedna/mega2@sha256:" + self.digests["genedna/mega2"])
        manifest.prepare_first_deploy_pins(
            {"mega2": "genedna/mega2:latest"},
            project="alpha",
            authority_root=self.root,
            manifest_doc=doc,
            docker=self.docker,
            registry=self.registry,
            policy="always",
            tx_id="tx-always",
            now="2026-01-01T00:01:00Z",
        )
        self.assertEqual(self.registry.calls, [("genedna/mega2", "linux/arm64", "latest")])
        self.assertEqual(self.docker.images["mega2-active/alpha/mega2:current"]["Id"], remote_id)

    def test_dl87_never_mutates_shared_latest_tag(self):
        doc = self.base_manifest()
        self.docker.add_image("genedna/mega2:latest")
        self.docker.add_image("genedna/mega2@sha256:" + self.digests["genedna/mega2"])
        self.docker.add_image("postgres@sha256:" + self.digests["postgres"])
        manifest.prepare_first_deploy_pins(
            self.image_refs,
            project="alpha",
            authority_root=self.root,
            manifest_doc=doc,
            docker=self.docker,
            registry=self.registry,
            policy="always",
            tx_id="tx-guard",
            now="2026-01-01T00:01:00Z",
        )
        shared = set(self.image_refs.values())
        self.assertEqual(tag_mutations(self.docker.calls, shared), [])
        tag_calls = [call for call in self.docker.calls if call[0] == "image" and call[1] == "tag"]
        self.assertEqual(len(tag_calls), 2)
        for call in tag_calls:
            self.assertTrue(call[3].startswith("mega2-active/alpha/"))
            self.assertTrue(call[3].endswith(":current"))

    def test_dl87_no_drift_downgrades_cli_pull_never(self):
        doc = self.pinned_state()
        plan = manifest.plan_pull_policy(
            "always", doc, self.image_refs, project="alpha", authority_root=self.root, docker=self.docker
        )
        self.assertTrue(plan["pinned"])
        self.assertTrue(plan["skip_explicit_pull"])
        self.assertEqual(plan["cli_pull"], "never")
        self.assertEqual(plan["override_file"], str(self.root / "pinned-images-override.yml"))
        plan_missing = manifest.plan_pull_policy(
            "missing", doc, self.image_refs, project="alpha", authority_root=self.root, docker=self.docker
        )
        self.assertEqual(plan_missing["cli_pull"], "never")
        drifted_refs = dict(self.image_refs)
        drifted_refs["mega2"] = "genedna/mega2:other"
        plan_drift = manifest.plan_pull_policy(
            "always", doc, drifted_refs, project="alpha", authority_root=self.root, docker=self.docker
        )
        self.assertFalse(plan_drift["pinned"])
        self.assertEqual(plan_drift["cli_pull"], "always")
        self.assertFalse(plan_drift["skip_explicit_pull"])

    def test_dl87_start_and_rebuild_registered_and_downgrade(self):
        self.assertIn("deploy", manifest.OPERATIONS)
        self.assertIn("start", manifest.OPERATIONS)
        self.assertIn("rebuild", manifest.OPERATIONS)
        doc = self.pinned_state()
        files = [self.base / "linux-storage-only-compose.yml"]
        services = ["mega2", "postgres"]
        for op in ("deploy", "start", "rebuild"):
            with self.subTest(op=op):
                entry = manifest.plan_regular_entry(
                    op,
                    "alpha",
                    files,
                    services,
                    self.image_refs,
                    pull="always",
                    authority_root=self.root,
                    manifest_doc=doc,
                    docker=self.docker,
                )
                argv = list(entry["argv"])
                self.assertEqual(argv[:2], ["compose", "-p"])
                self.assertIn(str(self.root / "pinned-images-override.yml"), argv)
                self.assertEqual(argv[argv.index("--pull") + 1], "never")
                self.assertIn("up", argv)
                if op == "rebuild":
                    self.assertIn("--force-recreate", argv)
                self.assertEqual(argv[-2:], ["mega2", "postgres"])
        start_argv = download_pull.up_argv(
            "alpha", files, services, op="start", pull="always", pinned=True
        )
        self.assertEqual(start_argv[list(start_argv).index("--pull") + 1], "never")

    def test_dl87_override_render_and_atomic_write(self):
        text = manifest.render_pinned_override("alpha", ["postgres", "mega2"])
        self.assertEqual(
            text,
            "services:\n"
            "  mega2:\n"
            "    image: mega2-active/alpha/mega2:current\n"
            "    pull_policy: never\n"
            "  postgres:\n"
            "    image: mega2-active/alpha/postgres:current\n"
            "    pull_policy: never\n",
        )
        bypass = manifest.render_pinned_override(
            "alpha", ["mega2", "website-db-init"], bypass_website_db_init=True
        )
        self.assertIn("env_file: !override []", bypass)
        self.assertIn("environment: !override {}", bypass)
        self.assertIn('entrypoint: ["/bin/sh", "-c", "exit 0"]', bypass)
        self.assertIn("command: []", bypass)
        replaced = []
        synced = []
        real_replace = os.replace

        def spy_replace(src, dst):
            replaced.append((str(src), str(dst)))
            return real_replace(src, dst)

        def spy_sync(path):
            synced.append(str(path))

        with mock.patch("os.replace", spy_replace):
            path = manifest.write_pinned_override(
                self.root, "alpha", ["mega2"], fsync_parent=spy_sync
            )
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertIn("pull_policy: never", path.read_text(encoding="utf-8"))
        self.assertTrue(
            any(dst.endswith("pinned-images-override.yml") and ".pinned-images-override.yml.tmp-" in src for src, dst in replaced)
        )
        self.assertIn(str(self.root), synced)
        self.assertEqual(compose_gen.effective_pull_policy("always", pinned=True), "never")
        self.assertEqual(compose_gen.effective_pull_policy("missing", pinned=False), "missing")
        args = compose_gen.apply_cli_pull_override(["compose", "up", "--pull", "always", "-d"], "always", pinned=True)
        self.assertEqual(args[args.index("--pull") + 1], "never")
        trailing = compose_gen.apply_cli_pull_override(["compose", "up", "--pull"], "always", pinned=True)
        self.assertEqual(trailing, ["compose", "up", "--pull", "never"])

    def test_dl87_download_pull_helpers(self):
        self.assertEqual(
            download_pull.split_image_ref("genedna/mega2:latest"), ("genedna/mega2", "latest", None)
        )
        self.assertEqual(
            download_pull.split_image_ref("localhost:5000/mega2"), ("localhost:5000/mega2", "latest", None)
        )
        digest = hexid("helper-digest")
        self.assertEqual(
            download_pull.digest_reference("genedna/mega2:latest", digest),
            "genedna/mega2@sha256:" + digest,
        )
        self.assertEqual(download_pull.effective_pull("always", pinned=True), "never")
        pinned = {
            "mega2": {"image_ref": "genedna/mega2:latest"},
            "postgres": {"image_ref": "postgres:18.7-alpine3.24"},
        }
        self.assertTrue(download_pull.should_downgrade(pinned, dict(self.image_refs)))
        self.assertFalse(download_pull.should_downgrade(pinned, {"mega2": "genedna/mega2:latest"}))
        digest_ref = "genedna/mega2@sha256:" + digest
        image_id = self.docker.add_image(digest_ref)
        result = download_pull.digest_first_pull(
            "alpha",
            "mega2",
            "genedna/mega2:latest",
            digest,
            docker=self.docker,
            authority_root=self.root,
            tx_id="tx-helper",
            fsync_parent=lambda path: None,
        )
        self.assertEqual(result["image_id"], image_id)
        self.assertEqual(result["current_tag"], "mega2-active/alpha/mega2:current")
        self.assertEqual(self.docker.images["mega2-active/alpha/mega2:current"]["Id"], image_id)
        self.assertFalse((self.root / "candidate-compose-tx-helper.yml").exists())
        self.assertEqual(tag_mutations(self.docker.calls, {"genedna/mega2:latest"}), [])
        self.assertFalse(hasattr(download_pull, "recover_current_tag"))

    def test_dl87_sh_40_ops_pull_downgrade_shell(self):
        sh = CARD / "scripts" / "deploy_local" / "sh_40_ops.sh"
        script = (
            "source \"$1\"; "
            "dl_pull_flag_for_up always 1; dl_pull_flag_for_up always 0; dl_pull_flag_for_up missing 1; "
            "dl_ops_command start; dl_ops_command rebuild; "
            "if dl_ops_command bogus 2>/dev/null; then exit 9; else printf 'refused\\n'; fi"
        )
        proc = subprocess.run(["bash", "-c", script, "bash", str(sh)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = proc.stdout.strip().splitlines()
        self.assertEqual(lines[0], "never")
        self.assertEqual(lines[1], "always")
        self.assertEqual(lines[2], "never")
        self.assertEqual(lines[3], "start")
        self.assertEqual(lines[4], "rebuild")
        self.assertEqual(lines[5], "refused")
        argv = subprocess.run(
            [
                "bash",
                "-c",
                "source \"$1\"; dl_compose_up_argv alpha always 1 /base.yml /override.yml",
                "bash",
                str(sh),
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(argv.returncode, 0, argv.stderr)
        tokens = argv.stdout.strip().splitlines()
        self.assertIn("/override.yml", tokens)
        self.assertEqual(tokens[tokens.index("--pull") + 1], "never")
        usage = subprocess.run(
            ["bash", "-c", "source \"$1\"; dl_ops_entry", "bash", str(sh)],
            capture_output=True,
            text=True,
        )
        self.assertEqual(usage.returncode, 2)
        self.assertIn("usage: deploy-local.sh deploy|start|rebuild --authority-root", usage.stderr)

    def test_dl87_should_downgrade_rejects_unpinned_extra_service(self):
        pinned = {
            "mega2": {"image_ref": "genedna/mega2:latest"},
            "postgres": {"image_ref": "postgres:18.7-alpine3.24"},
        }
        expanded = dict(self.image_refs)
        expanded["views"] = "genedna/megaui-views:latest"
        self.assertFalse(download_pull.should_downgrade(pinned, expanded))

    def test_dl12_pin_requires_platform_before_reuse_and_after_pull(self):
        ref = self.image_refs["mega2"]
        remote = "genedna/mega2@sha256:" + self.digests["genedna/mega2"]
        for bad in ({"Variant": "v6"}, {"Variant": ""}, {"Os": ""}, {"Architecture": ""},
                    {"Architecture": "amd64"}, {"Os": "windows"}):
            with self.subTest(bad=bad):
                docker = FakeDocker()
                good = {"Os": "linux", "Architecture": "arm", "Variant": "v7"}
                docker.add_image(ref, repo_digests=["genedna/mega2@sha256:" + hexid("old")])
                docker.images[ref].update({**good, **bad})
                kwargs = dict(authority_root=self.root, docker=docker, registry=self.registry,
                              platform="linux/arm/v7", tx_id="tx-platform")
                with self.assertRaises(manifest.AuthorityError) as missing:
                    manifest.pin_services("alpha", ["mega2"], self.image_refs, policy="never", **kwargs)
                self.assertEqual(missing.exception.code, "PINNED_IMAGE_MISSING")
                self.assertEqual(pin_mutations(docker.calls), [])
                remote_id = docker.add_image(remote)
                docker.images[remote].update({**good, **bad})
                with self.assertRaises(manifest.AuthorityError) as mismatch:
                    manifest.pin_services("alpha", ["mega2"], self.image_refs, policy="missing", **kwargs)
                self.assertEqual(mismatch.exception.code, "PLATFORM_MISMATCH")
                self.assertTrue(any(c[0] == "compose" and "pull" in c for c in docker.calls))
                self.assertFalse(any(c[:2] == ("image", "tag") for c in docker.calls))
                docker.images[remote].update(good)
                pins, report = manifest.pin_services("alpha", ["mega2"], self.image_refs, policy="missing", **kwargs)
                self.assertEqual(report["pulled"], ["mega2"])
                self.assertEqual(pins["mega2"]["image_id"], remote_id)

    def test_dl87_pin_services_never_policy_skips_registry_and_fails_when_absent(self):
        local_digest = hexid("local-only")
        local_id = "sha256:" + hexid("local-img-sha")
        self.docker.add_image(
            "genedna/mega2:latest",
            image_id=local_id,
            repo_digests=["genedna/mega2@sha256:" + local_digest],
        )
        pinned, report = manifest.pin_services(
            "alpha",
            ["mega2"],
            {"mega2": "genedna/mega2:latest"},
            authority_root=self.root,
            docker=self.docker,
            registry=self.registry,
            policy="never",
            tx_id="tx-never",
        )
        self.assertEqual(self.registry.calls, [])
        self.assertEqual(report["pulled"], [])
        self.assertEqual(pinned["mega2"]["image_id"], hexid("local-img-sha"))
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.pin_services(
                "alpha",
                ["postgres"],
                {"postgres": "postgres:18.7-alpine3.24"},
                authority_root=self.root,
                docker=self.docker,
                registry=self.registry,
                policy="never",
                tx_id="tx-never-miss",
            )
        self.assertEqual(caught.exception.code, "PINNED_IMAGE_MISSING")

    def test_dl87_mixed_tags_resolve_distinct_digests(self):
        doc = self.base_manifest()
        latest_digest = hexid("mega2-latest")
        pinned_digest = hexid("mega2-187")
        self.docker.manifests["genedna/mega2:latest"] = {
            "Descriptor": {"digest": "sha256:" + latest_digest, "platform": {"os": "linux", "architecture": "arm64"}}
        }
        self.docker.manifests["genedna/mega2:18.7"] = {
            "Descriptor": {"digest": "sha256:" + pinned_digest, "platform": {"os": "linux", "architecture": "arm64"}}
        }
        latest_id = self.docker.add_image("genedna/mega2@sha256:" + latest_digest)
        pinned_id = self.docker.add_image("genedna/mega2@sha256:" + pinned_digest)
        registry = manifest.DockerCliRegistry(self.docker)
        first = manifest.prepare_first_deploy_pins(
            {"mega2": "genedna/mega2:18.7"},
            project="alpha",
            authority_root=self.root,
            manifest_doc=doc,
            docker=self.docker,
            registry=registry,
            platform="linux/arm64",
            policy="always",
            tx_id="tx-mixed",
            now="2026-01-01T00:01:00Z",
        )
        inspects = [call[-1] for call in self.docker.calls if call and call[0] == "manifest"]
        self.assertIn("genedna/mega2:18.7", inspects)
        self.assertNotIn("genedna/mega2:latest", inspects)
        self.assertEqual(first["pinned"]["mega2"]["digest"], "sha256:" + pinned_digest)
        self.assertEqual(first["pinned"]["mega2"]["image_id"], pinned_id)
        self.assertNotEqual(first["pinned"]["mega2"]["image_id"], latest_id)
        other_root = self.base / "secrets" / "beta"
        other_root.mkdir(parents=True)
        other_doc = manifest.sync_manifest_durable(
            manifest.manifest_path(other_root),
            manifest.new_manifest("dep-2", "beta", str(other_root), now="2026-01-01T00:00:00Z"),
            fsync_parent=lambda path: None,
        )
        second = manifest.prepare_first_deploy_pins(
            {"mega2": "genedna/mega2:latest"},
            project="beta",
            authority_root=other_root,
            manifest_doc=other_doc,
            docker=self.docker,
            registry=registry,
            platform="linux/arm64",
            policy="always",
            tx_id="tx-mixed-latest",
            now="2026-01-01T00:02:00Z",
        )
        self.assertEqual(second["pinned"]["mega2"]["digest"], "sha256:" + latest_digest)
        self.assertEqual(second["pinned"]["mega2"]["image_id"], latest_id)

    def test_dl87_explicit_digest_never_policy_pulls_nothing(self):
        digest = hexid("explicit-digest")
        ref = "genedna/mega2@sha256:" + digest
        with self.assertRaises(manifest.AuthorityError) as missing:
            manifest.pin_services(
                "alpha",
                ["mega2"],
                {"mega2": ref},
                authority_root=self.root,
                docker=self.docker,
                registry=None,
                policy="never",
                tx_id="tx-digest-miss",
            )
        self.assertEqual(missing.exception.code, "PINNED_IMAGE_MISSING")
        self.assertFalse(any(call[0] == "compose" and "pull" in call for call in self.docker.calls))
        image_id = self.docker.add_image(ref)
        pinned, report = manifest.pin_services(
            "alpha",
            ["mega2"],
            {"mega2": ref},
            authority_root=self.root,
            docker=self.docker,
            registry=None,
            policy="never",
            tx_id="tx-digest-hit",
        )
        self.assertEqual(report["pulled"], [])
        self.assertEqual(pinned["mega2"]["image_id"], image_id)
        self.assertFalse(any(call[0] == "compose" and "pull" in call for call in self.docker.calls))

    def test_dl87_stale_first_deploy_cannot_replace_committed_pins(self):
        doc = self.base_manifest()
        stale = copy.deepcopy(doc)
        first_digest = self.digests["genedna/mega2"]
        first_id = self.docker.add_image("genedna/mega2@sha256:" + first_digest)
        manifest.prepare_first_deploy_pins(
            {"mega2": "genedna/mega2:latest"},
            project="alpha",
            authority_root=self.root,
            manifest_doc=doc,
            docker=self.docker,
            registry=self.registry,
            policy="always",
            tx_id="tx-first",
            now="2026-01-01T00:01:00Z",
        )
        replacement = hexid("replacement-digest")
        self.registry.digests["genedna/mega2"] = replacement
        self.docker.add_image("genedna/mega2@sha256:" + replacement)
        calls_before = len(self.docker.calls)
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.prepare_first_deploy_pins(
                {"mega2": "genedna/mega2:latest"},
                project="alpha",
                authority_root=self.root,
                manifest_doc=stale,
                docker=self.docker,
                registry=self.registry,
                policy="always",
                tx_id="tx-stale",
                now="2026-01-01T00:02:00Z",
            )
        self.assertEqual(caught.exception.code, "AUTHORITY_CONFLICT")
        saved = manifest.load_manifest(manifest.manifest_path(self.root))
        self.assertEqual(saved["pinned_images"]["mega2"]["image_id"], first_id)
        self.assertEqual(saved["pinned_images"]["mega2"]["digest"], "sha256:" + first_digest)
        self.assertEqual(self.docker.images["mega2-active/alpha/mega2:current"]["Id"], first_id)
        self.assertEqual(len(self.docker.calls), calls_before)

    def test_dl87_candidate_cleanup_failures_are_surfaced(self):
        doc = self.base_manifest()
        self.docker.add_image("genedna/mega2@sha256:" + self.digests["genedna/mega2"])
        real_unlink = Path.unlink

        def unlink_candidate(path_self, *args, **kwargs):
            if path_self.name.startswith("candidate-compose-"):
                raise PermissionError("candidate unlink blocked")
            return real_unlink(path_self, *args, **kwargs)

        with mock.patch.object(Path, "unlink", unlink_candidate):
            with self.assertRaises(manifest.AuthorityError) as caught:
                manifest.prepare_first_deploy_pins(
                    {"mega2": "genedna/mega2:latest"},
                    project="alpha",
                    authority_root=self.root,
                    manifest_doc=doc,
                    docker=self.docker,
                    registry=self.registry,
                    policy="always",
                    tx_id="tx-clean",
                    now="2026-01-01T00:01:00Z",
                    fsync_parent=lambda path: None,
                )
        self.assertEqual(caught.exception.code, "CANDIDATE_CLEANUP_FAILED")

        digest = hexid("helper-clean")
        self.docker.add_image("genedna/mega2@sha256:" + digest)

        candidate_name = "candidate-compose-tx-helper-clean.yml"

        def sync_fail(path):
            if not (Path(path) / candidate_name).exists():
                raise OSError("parent sync blocked")

        with self.assertRaises(manifest.AuthorityError) as helper_caught:
            download_pull.digest_first_pull(
                "alpha",
                "mega2",
                "genedna/mega2:latest",
                digest,
                docker=self.docker,
                authority_root=self.root,
                tx_id="tx-helper-clean",
                fsync_parent=sync_fail,
            )
        self.assertEqual(helper_caught.exception.code, "CANDIDATE_CLEANUP_FAILED")

        def pull_fail(args):
            if args and args[0] == "compose" and "pull" in args:
                raise RuntimeError("pull exploded")

        self.docker.on_call = pull_fail
        with mock.patch.object(Path, "unlink", unlink_candidate):
            with self.assertRaises(RuntimeError) as primary:
                download_pull.digest_first_pull(
                    "alpha",
                    "mega2",
                    "genedna/mega2:latest",
                    digest,
                    docker=self.docker,
                    authority_root=self.root,
                    tx_id="tx-helper-primary",
                    fsync_parent=lambda path: None,
                )
        self.assertEqual(str(primary.exception), "pull exploded")

    def test_dl87_single_arch_manifest_hashes_raw_bytes(self):
        raw = '{"schemaVersion":2,"mediaType":"application/vnd.docker.distribution.manifest.v2+json"}'
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        self.docker.manifests["postgres:18.7-alpine3.24"] = {
            "schemaVersion": 2,
            "mediaType": "application/vnd.docker.distribution.manifest.v2+json",
            "config": {"digest": "sha256:" + hexid("config")},
        }
        self.docker.raw_manifests["postgres:18.7-alpine3.24"] = raw
        registry = manifest.DockerCliRegistry(self.docker)
        resolved = registry.resolve("postgres", "linux/arm64", "18.7-alpine3.24")
        self.assertEqual(resolved, "sha256:" + digest)
        self.docker.raw_manifests.pop("postgres:18.7-alpine3.24")
        with self.assertRaises(manifest.AuthorityError) as caught:
            registry.resolve("postgres", "linux/arm64", "18.7-alpine3.24")
        self.assertEqual(caught.exception.code, "DIGEST_RESOLUTION_FAILED")
        inspects = [call[-1] for call in self.docker.calls if call and call[0] == "manifest"]
        self.assertTrue(inspects)
        self.assertTrue(all(item == "postgres:18.7-alpine3.24" for item in inspects))

    def test_wizard_hold_pins_before_ready_and_refuses_drift_before_pull(self):
        self.ready_authority()
        ready = self.base / "ready"
        release = self.base / "release"
        release.write_text("release\n")
        refs = {"mega2": self.image_refs["mega2"]}
        args = ["hold-session", "--project", "alpha", "--op", "deploy", "--authority-root",
                str(self.root), "--ready", str(ready), "--release-fifo", str(release),
                "--compose-file", "base.yml", "--pull", "always", "--config-refs"]
        candidate = []

        def record(call):
            if call[0] == "compose" and "pull" in call:
                self.assertFalse(ready.exists())
                candidate.append(Path(call[call.index("-f") + 1]).read_text())

        self.docker.on_call = record
        with mock.patch.object(manifest, "DockerClient", return_value=self.docker), \
                mock.patch.object(manifest, "DockerCliRegistry", return_value=self.registry):
            rc = manifest.cli(args + [json.dumps(refs)])
            self.assertEqual(rc, 0, ready.read_text())
            self.assertEqual(ready.read_text(), "ok\n")
            self.assertEqual(len(candidate), 1)
            self.assertIn("genedna/mega2@sha256:" + self.digests["genedna/mega2"], candidate[0])
            self.assertNotIn(":latest", candidate[0])
            self.assertIn(manifest.pinned_tag("alpha", "mega2"), manifest.override_path(self.root).read_text())
            self.assertEqual(tag_mutations(self.docker.calls, set(refs.values())), [])
            self.docker.calls.clear()
            self.assertEqual(manifest.cli(args + [json.dumps({"mega2": "genedna/mega2:v2"})]), 3)
            self.assertEqual(json.loads(ready.read_text())["error"]["code"], "IMAGE_DRIFT_BLOCKED")
            self.assertEqual(self.docker.calls, [])

    def test_bundle_watch_uses_pinned_graph_baseline_and_up(self):
        doc = self.pinned_state()
        override = manifest.write_pinned_override(self.root, "alpha", sorted(self.image_refs))
        base = self.base / "stack.yml"
        services = {key: {"image": ref, "pull_policy": "always"} for key, ref in self.image_refs.items()}
        base.write_text(json.dumps({"services": services}))
        log = self.base / "calls"
        stub = self.base / "docker"
        script = ["#!/bin/sh", 'echo "$*" >> "$MEGA2_DEPLOY_DIR/calls"', 'case "$*" in']
        for name, entry in doc["pinned_images"].items():
            script.append("  'image inspect " + manifest.pinned_tag("alpha", name) +
                          "') echo '" + json.dumps([{"Id": entry["image_id"]}]) + "' ;;")
        rows = [{"ID": key, "Service": key, "State": "running"} for key in services]
        script.extend([
            '  *"config --format json"*) PATH="$ORIGINAL_PATH" exec docker "$@" ;;',
            '  *"up -d"*) touch "$MEGA2_DEPLOY_DIR/started" ;;',
            '  *"ps --all"*) if test -f "$MEGA2_DEPLOY_DIR/started"; then',
            "    echo '" + json.dumps(rows) + "'; else echo '[]'; fi ;;",
            "  *) exit 1 ;;", "esac",
        ])
        stub.write_text("\n".join(script) + "\n")
        stub.chmod(0o700)
        env = dict(os.environ, MEGA2_DEPLOY_DIR=str(self.base), ORIGINAL_PATH=os.environ["PATH"],
                   PATH=str(self.base) + os.pathsep + os.environ["PATH"])
        cmd = [str(CARD / "deploy-local.sh"), "watch", "--project", "alpha", "--compose-file", str(base),
               "--timeout", "10", "--interval", "0.05"]

        def run(*tail):
            log.write_text("")
            return subprocess.run(cmd + list(tail), env=env, capture_output=True, text=True, timeout=20)

        result = run()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        prefix = f"compose -p alpha -f {base} -f {override} "
        calls = log.read_text().splitlines()
        for suffix in ("config --format json", "ps --all --format json", "up -d --pull never"):
            self.assertIn(prefix + suffix, calls)
        for tail in (("--", "--pull", "always"), ("--", "--pull=missing")):
            result = run(*tail)
            self.assertIn("INVALID_ARGUMENT", result.stderr)
            self.assertNotIn("up -d", log.read_text())
        services["mega2"]["image"] = "genedna/mega2:v2"
        base.write_text(json.dumps({"services": services}))
        result = run()
        self.assertIn("IMAGE_DRIFT_BLOCKED", result.stderr)
        self.assertNotIn("up -d", log.read_text())
        logged = log.read_text()
        self.assertNotIn("--pull", logged)
        self.assertFalse(any("pull" in line.split() for line in logged.splitlines()), logged)

    def test_dl87_ops_entry_records_pinned_up_without_latest_pull(self):
        doc = self.ready_authority()
        self.docker.add_image("genedna/mega2@sha256:" + self.digests["genedna/mega2"])
        compose = self.base / "stack.yml"
        compose.write_text("services:\n  mega2:\n    image: genedna/mega2:latest\n", encoding="utf-8")
        result = manifest.execute_ops_entry(
            "start",
            project="alpha",
            authority_root=self.root,
            image_refs={"mega2": "genedna/mega2:latest"},
            files=[str(compose)],
            services=["mega2"],
            pull="always",
            docker=self.docker,
            registry=self.registry,
            tx_id="tx-ops",
            now="2026-01-01T00:01:00Z",
        )
        self.assertEqual(result["pull_plan"]["cli_pull"], "never")
        self.assertTrue(result["pull_plan"]["pinned"])
        argv = list(result["argv"])
        self.assertEqual(argv[argv.index("--pull") + 1], "never")
        self.assertIn(str(self.root / "pinned-images-override.yml"), argv)
        self.assertEqual(result["executed"]["rc"], 0)
        up_calls = [call for call in self.docker.calls if call and call[0] == "compose" and "up" in call]
        self.assertEqual(len(up_calls), 1)
        self.assertEqual(up_calls[0][up_calls[0].index("--pull") + 1], "never")
        self.assertEqual(tag_mutations(self.docker.calls, {"genedna/mega2:latest"}), [])
        self.assertTrue((self.root / "pinned-images-override.yml").exists())
        saved = manifest.load_manifest(manifest.manifest_path(self.root))
        self.assertIn("mega2", saved["pinned_images"])
        self.assertEqual(doc["authority_tx_id"], 1)

    def test_dl87_ops_entry_refuses_frozen_fenced_and_locked_with_zero_pin_mutations(self):
        compose = self.base / "stack.yml"
        compose.write_text("services:\n  mega2:\n    image: genedna/mega2:latest\n", encoding="utf-8")
        self.ready_authority(state="migrated-out")
        before = list(self.docker.calls)
        with self.assertRaises(manifest.AuthorityError) as frozen:
            manifest.execute_ops_entry(
                "start",
                project="alpha",
                authority_root=self.root,
                image_refs={"mega2": "genedna/mega2:latest"},
                files=[str(compose)],
                services=["mega2"],
                docker=self.docker,
                registry=self.registry,
            )
        self.assertEqual(frozen.exception.code, "AUTHORITY_STATE_BLOCKED")
        self.assertEqual(pin_mutations(self.docker.calls[len(before):]), [])
        self.assertFalse((self.root / "pinned-images-override.yml").exists())

        saved = manifest.load_manifest(manifest.manifest_path(self.root))
        saved["challenge_state"] = "clean"
        manifest.sync_manifest_durable(manifest.manifest_path(self.root), saved, fsync_parent=lambda path: None)
        (self.root / "update-fence-state.json").write_text("{}", encoding="utf-8")
        before = list(self.docker.calls)
        with self.assertRaises(manifest.AuthorityError) as fenced:
            manifest.execute_ops_entry(
                "start",
                project="alpha",
                authority_root=self.root,
                image_refs={"mega2": "genedna/mega2:latest"},
                files=[str(compose)],
                services=["mega2"],
                docker=self.docker,
                registry=self.registry,
            )
        self.assertEqual(fenced.exception.code, "RESIDUAL_FENCE_STATE")
        self.assertEqual(pin_mutations(self.docker.calls[len(before):]), [])
        (self.root / "update-fence-state.json").unlink()

        owner = manifest.current_owner(self.root)
        self.docker.add_container(
            "mega2-lock-alpha",
            image="nginx:stable-alpine",
            labels={
                "com.mega2.lock_token": "a" * 64,
                "com.mega2.owner_host_id": owner["host_id"],
                "com.mega2.owner_boot_id": owner["boot_id"],
                "com.mega2.owner_pid": str(owner["pid"]),
                "com.mega2.owner_pid_starttime": str(owner["pid_starttime"]),
                "com.mega2.authority_root": str(self.root),
            },
        )
        before = list(self.docker.calls)
        with self.assertRaises(manifest.AuthorityError) as locked:
            manifest.execute_ops_entry(
                "start",
                project="alpha",
                authority_root=self.root,
                image_refs={"mega2": "genedna/mega2:latest"},
                files=[str(compose)],
                services=["mega2"],
                docker=self.docker,
                registry=self.registry,
            )
        self.assertEqual(locked.exception.code, "LOCK_HELD")
        self.assertEqual(pin_mutations(self.docker.calls[len(before):]), [])

    def test_dl87_plan_only_is_read_only(self):
        doc = self.ready_authority()
        compose = self.base / "stack.yml"
        compose.write_text("services:\n  mega2:\n    image: genedna/mega2:latest\n", encoding="utf-8")
        before_manifest = manifest.manifest_path(self.root).read_bytes()
        before_calls = list(self.docker.calls)
        result = manifest.execute_ops_entry(
            "start",
            project="alpha",
            authority_root=self.root,
            image_refs={"mega2": "genedna/mega2:latest"},
            files=[str(compose)],
            services=["mega2"],
            pull="always",
            docker=self.docker,
            registry=self.registry,
            execute=False,
        )
        self.assertTrue(result["pull_plan"]["plan_only"])
        self.assertEqual(result["argv"][result["argv"].index("--pull") + 1], "never")
        self.assertEqual(manifest.manifest_path(self.root).read_bytes(), before_manifest)
        self.assertFalse((self.root / "pinned-images-override.yml").exists())
        self.assertEqual(pin_mutations(self.docker.calls[len(before_calls):]), [])
        self.assertEqual(doc["authority_tx_id"], 1)
        self.assertEqual(self.registry.calls, [("genedna/mega2", "linux/arm64", "latest")])

    def test_dl87_inconclusive_current_inspect_does_not_fall_back_to_floating_pull(self):
        doc = self.pinned_state()
        tag = manifest.pinned_tag("alpha", "mega2")

        def hook(args):
            if args[:3] == ("image", "inspect", tag):
                return 1, "", "temporary inspection failure"
            return None

        self.docker.on_call = hook
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.plan_pull_policy(
                "always", doc, self.image_refs, project="alpha", authority_root=self.root, docker=self.docker
            )
        self.assertEqual(caught.exception.code, "DAEMON_UNREACHABLE")

    def test_dl87_current_tag_mismatch_fails_closed(self):
        doc = self.pinned_state()
        tag = manifest.pinned_tag("alpha", "mega2")
        self.docker.images[tag]["Id"] = hexid("other-image")
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.plan_pull_policy(
                "always", doc, self.image_refs, project="alpha", authority_root=self.root, docker=self.docker
            )
        self.assertEqual(caught.exception.code, "CURRENT_TAG_UNVERIFIED")

    def test_dl87_copied_manifest_cannot_pin_from_another_root(self):
        self.pinned_state()
        other = self.base / "secrets" / "copied"
        other.mkdir(parents=True)
        copied = manifest.load_manifest(manifest.manifest_path(self.root))
        (other / "deployment-manifest.json").write_text(json.dumps(copied), encoding="utf-8")
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.plan_pull_policy(
                "always",
                copied,
                self.image_refs,
                project="alpha",
                authority_root=other,
                docker=self.docker,
            )
        self.assertEqual(caught.exception.code, "AUTHORITY_CONFLICT")

    def test_dl87_variant_digest_selection_keeps_requested_arm_variant(self):
        v6 = hexid("arm-v6")
        v7 = hexid("arm-v7")
        payload = [
            {"Descriptor": {"digest": "sha256:" + v6, "platform": {"os": "linux", "architecture": "arm", "variant": "v6"}}},
            {"Descriptor": {"digest": "sha256:" + v7, "platform": {"os": "linux", "architecture": "arm", "variant": "v7"}}},
        ]
        self.docker.manifests["genedna/mega2:latest"] = payload
        registry = manifest.DockerCliRegistry(self.docker)
        self.assertEqual(registry.resolve("genedna/mega2", "linux/arm/v7", "latest"), "sha256:" + v7)
        self.docker.manifests["genedna/mega2:latest"] = list(reversed(payload))
        self.assertEqual(registry.resolve("genedna/mega2", "linux/arm/v7", "latest"), "sha256:" + v7)
        with self.assertRaises(manifest.AuthorityError) as caught:
            registry.resolve("genedna/mega2", "linux/arm", "latest")
        self.assertEqual(caught.exception.code, "DIGEST_RESOLUTION_FAILED")

    def test_dl87_pin_lock_serializes_publication(self):
        lock_path = self.root / ".pinned-images.lock"
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        entered = {"value": False}

        def waiter():
            with manifest.pinned_images_lock(self.root):
                entered["value"] = True

        thread = threading.Thread(target=waiter)
        thread.start()
        time.sleep(0.2)
        self.assertFalse(entered["value"])
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
        thread.join(2)
        self.assertTrue(entered["value"])
        self.assertFalse(thread.is_alive())

    def test_dl87_failed_compose_up_is_reported(self):
        self.ready_authority()
        self.docker.add_image("genedna/mega2@sha256:" + self.digests["genedna/mega2"])
        self.docker.up_rc = 1
        self.docker.up_err = "compose up failed"
        compose = self.base / "stack.yml"
        compose.write_text("services:\n  mega2:\n    image: genedna/mega2:latest\n", encoding="utf-8")
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.execute_ops_entry(
                "start",
                project="alpha",
                authority_root=self.root,
                image_refs={"mega2": "genedna/mega2:latest"},
                files=[str(compose)],
                services=["mega2"],
                docker=self.docker,
                registry=self.registry,
            )
        self.assertEqual(caught.exception.code, "COMPOSE_UP_FAILED")

    def test_dl87_daemon_platform_selects_amd64_and_arm64(self):
        amd = hexid("amd64-digest")
        arm = hexid("arm64-digest")
        self.docker.manifests["genedna/mega2:latest"] = [
            {"Descriptor": {"digest": "sha256:" + amd, "platform": {"os": "linux", "architecture": "amd64"}}},
            {"Descriptor": {"digest": "sha256:" + arm, "platform": {"os": "linux", "architecture": "arm64"}}},
        ]
        registry = manifest.DockerCliRegistry(self.docker)
        self.docker.platform = "linux/amd64"
        self.assertEqual(manifest.resolve_daemon_platform(self.docker), "linux/amd64")
        self.assertEqual(registry.resolve("genedna/mega2", "linux/amd64", "latest"), "sha256:" + amd)
        self.docker.platform = "linux/arm64"
        self.assertEqual(registry.resolve("genedna/mega2", manifest.resolve_daemon_platform(self.docker), "latest"), "sha256:" + arm)
        self.docker.platform = ""
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.resolve_daemon_platform(self.docker)
        self.assertEqual(caught.exception.code, "PLATFORM_UNKNOWN")


DOCKER_SHIM = r'''#!/usr/bin/env python3
import hashlib, json, os, sys
from pathlib import Path

state_path = Path(os.environ["DL87_DOCKER_STATE"])
log_path = Path(os.environ["DL87_DOCKER_LOG"])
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
    pull_at = args.index("pull")
    index = pull_at + 1
    while index < len(args):
        token = args[index]
        if token in ("--dry-run", "--ignore-buildable", "--ignore-pull-failures", "--include-deps", "--quiet", "-q"):
            index += 1
            continue
        if token == "--policy" or token.startswith("--policy="):
            index += 2 if token == "--policy" else 1
            continue
        if token.startswith("-"):
            sys.stderr.write("unknown flag: " + token + "\n")
            sys.exit(1)
        index += 1
    refs = [token for token in args if "@sha256:" in token]
    for index, token in enumerate(args):
        if token == "-f" and index + 1 < len(args):
            text = Path(args[index + 1]).read_text(encoding="utf-8")
            for line in text.splitlines():
                stripped = line.strip()
                if stripped.startswith("image:") and "@sha256:" in stripped:
                    refs.append(stripped.split("image:", 1)[1].strip())
    for token in refs:
        image_id = "sha256:" + hashlib.sha256(token.encode("utf-8")).hexdigest()
        state["images"][token] = {"Id": image_id, "Os": "linux", "Architecture": state["platform"].split("/")[1], "RepoTags": [], "RepoDigests": [token]}
    save()
    sys.exit(0)
if args and args[0] == "compose":
    sys.exit(0)
sys.stderr.write("unsupported docker argv: " + " ".join(args) + "\n")
sys.exit(1)
'''


class R4HardeningTests(unittest.TestCase):
    def setUp(self):
        PinningTests.setUp(self)

    def base_manifest(self, pinned=None, state="clean"):
        return PinningTests.base_manifest(self, pinned=pinned, state=state)

    def ready_authority(self, state="clean"):
        return PinningTests.ready_authority(self, state=state)

    def _restore_local_auth(self):
        return PinningTests._restore_local_auth(self)

    def pinned_state(self):
        return PinningTests.pinned_state(self)

    def test_dl87_cold_bootstrap_never_pulls_shared_latest(self):
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.execute_ops_entry(
                "start",
                project="alpha",
                authority_root=str(self.root),
                image_refs={"mega2": "genedna/mega2:latest"},
                files=[],
                services=["mega2"],
                pull="never",
                docker=self.docker,
                registry=self.registry,
            )
        self.assertEqual(caught.exception.code, "ANCHOR_IMAGE_UNSUPPORTED")
        self.assertFalse(any(call[:2] == ("image", "pull") for call in self.docker.calls))

    def test_dl87_lock_is_rechecked_after_pull_before_tagging(self):
        self.ready_authority()

        def lose_lock(args):
            if args and args[0] == "compose" and "pull" in args:
                self.docker.containers.clear()
            return None

        self.docker.on_call = lose_lock
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.execute_ops_entry(
                "start",
                project="alpha",
                authority_root=str(self.root),
                image_refs=self.image_refs,
                files=[],
                services=sorted(self.image_refs),
                pull="always",
                docker=self.docker,
                registry=self.registry,
            )
        self.assertEqual(caught.exception.code, "LOCK_IDENTITY_MISMATCH")
        self.assertFalse(any(call[:2] == ("image", "tag") for call in self.docker.calls))
        self.assertFalse((self.root / "pinned-images-override.yml").exists())

    def test_dl87_canonical_override_is_last_and_arm64_v8_is_compatible(self):
        self.pinned_state()
        base = self.base / "base.yml"
        base.write_text("services:\n  mega2:\n    image: genedna/mega2:latest\n", encoding="utf-8")
        override = str(manifest.override_path(self.root))
        planned = manifest.plan_regular_entry(
            "start", "alpha", [override, str(base)], ["mega2"], self.image_refs,
            pull="always", authority_root=str(self.root),
            manifest_doc=manifest.load_manifest(manifest.manifest_path(self.root)), docker=self.docker,
        )
        self.assertEqual(planned["argv"][planned["argv"].index("--pull") + 1], "never")
        files = [planned["argv"][i + 1] for i, item in enumerate(planned["argv"]) if item == "-f"]
        self.assertEqual(files[-1], override)
        self.assertTrue(manifest._platform_matches("linux/arm64", "linux", "arm64", "v8"))

    def test_dl87_plan_only_never_uses_local_digest_without_registry(self):
        self.ready_authority()
        digest = self.digests["genedna/mega2"]
        self.docker.add_image(
            "genedna/mega2:latest", repo_digests=[f"genedna/mega2@sha256:{digest}"]
        )
        result = manifest.execute_ops_entry(
            "start",
            project="alpha",
            authority_root=str(self.root),
            image_refs={"mega2": "genedna/mega2:latest"},
            files=[],
            services=["mega2"],
            pull="never",
            docker=self.docker,
            registry=self.registry,
            execute=False,
        )
        self.assertTrue(result["pull_plan"]["plan_only"])
        self.assertEqual(self.registry.calls, [])


class ShellEntryPointTests(unittest.TestCase):
    """Pinned deploy/start/rebuild are reachable through the shipped entry points."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "secrets" / "alpha"
        self.root.mkdir(parents=True)
        self.bin = self.base / "bin"
        self.bin.mkdir()
        shim = self.bin / "docker"
        shim.write_text(DOCKER_SHIM, encoding="utf-8")
        shim.chmod(0o755)
        self.state = self.base / "docker-state.json"
        self.log = self.base / "docker-log.jsonl"
        self.local_auth = self.base / "local-auth"
        self.local_auth.mkdir()
        digest = hexid("entry-digest")
        self.digest = digest
        self.amd_digest = hexid("entry-amd64")
        self.arm_digest = hexid("entry-arm64")
        labels = {
            "com.mega2.deployment_id": "dep-entry",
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
                        }
                    },
                    "manifests": {
                        "genedna/mega2:latest": [
                            {
                                "Descriptor": {
                                    "digest": "sha256:" + self.amd_digest,
                                    "platform": {"os": "linux", "architecture": "amd64"},
                                }
                            },
                            {
                                "Descriptor": {
                                    "digest": "sha256:" + self.arm_digest,
                                    "platform": {"os": "linux", "architecture": "arm64"},
                                }
                            },
                        ]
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
        doc = manifest.new_manifest("dep-entry", "alpha", str(self.root), now="2026-01-01T00:00:00Z")
        manifest.sync_manifest_durable(manifest.manifest_path(self.root), doc, fsync_parent=lambda path: None)
        record_dir = self.local_auth / "alpha"
        record_dir.mkdir()
        record = record_dir / ".mega2-authority.json"
        record.write_text(
            json.dumps(
                {
                    "deployment_id": "dep-entry",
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
        self.compose = self.base / "stack.yml"
        self.compose.write_text("services:\n  mega2:\n    image: genedna/mega2:latest\n", encoding="utf-8")

    def env(self):
        env = os.environ.copy()
        env["PATH"] = str(self.bin) + os.pathsep + env.get("PATH", "")
        env["DL87_DOCKER_STATE"] = str(self.state)
        env["DL87_DOCKER_LOG"] = str(self.log)
        env["MEGA2_LOCAL_AUTHORITY_DIR"] = str(self.local_auth)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return env

    def ops_args(self, command):
        return [
            command,
            "--authority-root",
            str(self.root),
            "--project",
            "alpha",
            "--config-refs",
            json.dumps({"mega2": "genedna/mega2:latest"}),
            "--compose-file",
            str(self.compose),
            "--pull",
            "always",
        ]

    def recorded_calls(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def assert_pinned_start(self, proc, digest=None):
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["op"], "start")
        self.assertEqual(payload["cli_pull"], "never")
        self.assertTrue(payload["pinned"])
        self.assertEqual(payload["argv"][payload["argv"].index("--pull") + 1], "never")
        calls = self.recorded_calls()
        self.assertTrue(any(call[:2] == ["manifest", "inspect"] or (call and call[0] == "manifest") for call in calls))
        self.assertFalse(any(call[:2] == ["image", "pull"] and str(call[-1]).endswith(":latest") for call in calls))
        self.assertFalse(any(call[:2] == ["image", "tag"] and str(call[-1]).endswith(":latest") for call in calls))
        pull_calls = [call for call in calls if call and call[0] == "compose" and "pull" in call]
        self.assertEqual(len(pull_calls), 1)
        self.assertTrue(any("candidate-compose-" in item for item in pull_calls[0]))
        up_calls = [call for call in calls if call and call[0] == "compose" and "up" in call]
        self.assertEqual(len(up_calls), 1)
        self.assertEqual(up_calls[0][up_calls[0].index("--pull") + 1], "never")
        override = self.root / "pinned-images-override.yml"
        self.assertTrue(override.exists())
        self.assertIn("mega2-active/alpha/mega2:current", override.read_text(encoding="utf-8"))
        if digest:
            saved = manifest.load_manifest(manifest.manifest_path(self.root))
            self.assertEqual(saved["pinned_images"]["mega2"]["digest"], "sha256:" + digest)

    def test_dl87_shell_entry_point_dispatches(self):
        sh = CARD / "scripts" / "deploy_local" / "sh_40_ops.sh"
        proc = subprocess.run(["bash", str(sh), "manifest", "version"], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["schema_version"], 1)
        refused = subprocess.run(["bash", str(sh), "authority", "bogus"], capture_output=True, text=True)
        self.assertEqual(refused.returncode, 2, refused.stderr)
        self.assertIn("usage:", refused.stderr)
        bundle = CARD / "deploy-local.sh"
        unknown = subprocess.run(["bash", str(bundle), "start"], capture_output=True, text=True)
        self.assertNotEqual(unknown.returncode, 0)
        self.assertIn("UNKNOWN_SUBCOMMAND", unknown.stderr + unknown.stdout)

    def test_dl87_sh_40_start_runs_pinned_path(self):
        sh = CARD / "scripts" / "deploy_local" / "sh_40_ops.sh"
        proc = subprocess.run(
            ["bash", str(sh), "manifest", *self.ops_args("start")],
            capture_output=True,
            text=True,
            env=self.env(),
        )
        self.assert_pinned_start(proc, digest=self.arm_digest)

    def test_dl87_bundle_manifest_start_and_rebuild_are_registered(self):
        bundle = CARD / "deploy-local.sh"
        start = subprocess.run(
            ["bash", str(bundle), "manifest", *self.ops_args("start")],
            capture_output=True,
            text=True,
            env=self.env(),
        )
        self.assert_pinned_start(start, digest=self.arm_digest)
        rebuild_root = self.base / "secrets" / "rebuild"
        rebuild_root.mkdir(parents=True)
        labels = {
            "com.mega2.deployment_id": "dep-rebuild",
            "com.mega2.authority_root": str(rebuild_root),
            "com.mega2.project": "rebuild",
            "com.mega2.authority_schema": "1",
        }
        state = json.loads(self.state.read_text(encoding="utf-8"))
        auth_id = hexid("auth-rebuild")
        state["containers"][auth_id] = {
            "Id": auth_id,
            "Name": "/mega2-auth-rebuild",
            "Image": "nginx:stable-alpine",
            "Config": {"Image": "nginx:stable-alpine", "Labels": labels},
            "State": {"Running": True},
            "HostConfig": {"RestartPolicy": {"Name": "always"}},
            "Mounts": [{
                "Type": "volume",
                "Name": "mega2-auth-rebuild",
                "Destination": "/var/run/mega2-authority-pin",
                "RW": False,
            }],
        }
        state["volumes"]["mega2-auth-rebuild"] = {"Name": "mega2-auth-rebuild", "Labels": labels}
        self.state.write_text(json.dumps(state), encoding="utf-8")
        doc = manifest.new_manifest("dep-rebuild", "rebuild", str(rebuild_root), now="2026-01-01T00:00:00Z")
        manifest.sync_manifest_durable(manifest.manifest_path(rebuild_root), doc, fsync_parent=lambda path: None)
        record_dir = self.local_auth / "rebuild"
        record_dir.mkdir()
        record = record_dir / ".mega2-authority.json"
        record.write_text(
            json.dumps(
                {
                    "deployment_id": "dep-rebuild",
                    "project": "rebuild",
                    "authority_root": str(rebuild_root),
                    "pin_volume": "mega2-auth-rebuild",
                    "pin_mount": "/var/run/mega2-authority-pin",
                    "readonly": True,
                    "compose_reference": "mega2-auth-rebuild:/var/run/mega2-authority-pin:ro",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        os.chmod(record, 0o600)
        self.log.write_text("", encoding="utf-8")
        rebuild = subprocess.run(
            [
                "bash",
                str(bundle),
                "manifest",
                "rebuild",
                "--authority-root",
                str(rebuild_root),
                "--project",
                "rebuild",
                "--config-refs",
                json.dumps({"mega2": "genedna/mega2:latest"}),
                "--compose-file",
                str(self.compose),
                "--pull",
                "always",
            ],
            capture_output=True,
            text=True,
            env=self.env(),
        )
        self.assertEqual(rebuild.returncode, 0, rebuild.stderr + rebuild.stdout)
        payload = json.loads(rebuild.stdout)
        self.assertEqual(payload["op"], "rebuild")
        self.assertIn("--force-recreate", payload["argv"])
        self.assertEqual(payload["argv"][payload["argv"].index("--pull") + 1], "never")

    def test_dl87_cli_platform_defaults_to_daemon_and_plan_only_is_read_only(self):
        bundle = CARD / "deploy-local.sh"
        state = json.loads(self.state.read_text(encoding="utf-8"))
        state["platform"] = "linux/amd64"
        self.state.write_text(json.dumps(state), encoding="utf-8")
        before = manifest.manifest_path(self.root).read_bytes()
        plan = subprocess.run(
            ["bash", str(bundle), "manifest", *self.ops_args("start"), "--plan-only"],
            capture_output=True,
            text=True,
            env=self.env(),
        )
        self.assertEqual(plan.returncode, 0, plan.stderr + plan.stdout)
        payload = json.loads(plan.stdout)
        self.assertTrue(payload["plan_only"])
        self.assertEqual(payload["platform"], "linux/amd64")
        self.assertEqual(manifest.manifest_path(self.root).read_bytes(), before)
        self.assertFalse((self.root / "pinned-images-override.yml").exists())
        self.assertFalse(any(call and call[0] == "compose" for call in self.recorded_calls()))
        start = subprocess.run(
            ["bash", str(bundle), "manifest", *self.ops_args("start")],
            capture_output=True,
            text=True,
            env=self.env(),
        )
        self.assert_pinned_start(start, digest=self.amd_digest)
        self.assertEqual(json.loads(start.stdout)["platform"], "linux/amd64")

    def test_dl87_status_defaults_survive_pin_cli(self):
        # The in-set status entry is sh_40_ops.sh; Wave 3 DL-11 owns the
        # bundled events-CLI routing in sh_00_base.sh.
        adapter = CARD / "scripts" / "deploy_local" / "sh_40_ops.sh"
        env = self.env()
        env["MEGA2_DEPLOY_DIR"] = str(self.base)
        env["MEGA2_PROJECT"] = "alpha"
        proc = subprocess.run(
            ["bash", str(adapter), "status", "--json"],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["overall"], "unmanaged")


if __name__ == "__main__":
    unittest.main()
