"""DL-120 tests: pre-pull IMAGE_DRIFT_BLOCKED, tag recovery, PINNED_IMAGE_MISSING."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

CARD = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(CARD / "scripts"))
from deploy_local.py import manifest, updater


def hexid(seed):
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


class FakeDocker:
    def __init__(self):
        self.calls = []
        self.images = {}
        self.on_call = None
        self.counter = 0

    def next_id(self):
        self.counter += 1
        return hexid("fake-%d" % self.counter)

    def add_image(self, ref, image_id=None, repo_digests=None):
        image_id = image_id or self.next_id()
        self.images[ref] = {"Id": image_id, "RepoTags": [ref], "RepoDigests": list(repo_digests or [])}
        return image_id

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
            self.on_call(args)
        if not args:
            return 1, "", "no args"
        head = args[0]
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
        if head == "compose":
            return 0, "", ""
        return 0, "", ""


class MisTagDocker(FakeDocker):
    """`image tag` reports success but leaves the requested tag on another id."""

    def __init__(self, wrong_id):
        super().__init__()
        self.wrong_id = wrong_id

    def run(self, *args):
        args = tuple(str(a) for a in args)
        if args[:2] == ("image", "tag"):
            self.calls.append(args)
            if self.on_call is not None:
                self.on_call(args)
            self.images[args[3]] = {"Id": self.wrong_id, "RepoTags": [args[3]], "RepoDigests": []}
            return 0, "", ""
        return super().run(*args)


def tag_or_pull_mutations(calls):
    bad = []
    for args in calls:
        if not args:
            continue
        if args[0] == "image" and len(args) >= 2 and args[1] in ("tag", "pull"):
            bad.append(args)
        if args[0] == "compose" and ("pull" in args or "up" in args):
            bad.append(args)
    return bad


class DriftGuardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "secrets" / "alpha"
        self.root.mkdir(parents=True)
        self.docker = FakeDocker()
        self.digest = hexid("digest-mega2")
        self.pinned_id = hexid("pin-mega2")
        self.other_id = hexid("other-mega2")
        self.ref = "genedna/mega2:latest"
        self.digest_ref = "genedna/mega2@sha256:" + self.digest
        self.entry = {
            "image_ref": self.ref,
            "image_id": self.pinned_id,
            "digest": "sha256:" + self.digest,
            "digest_ref": self.digest_ref,
            "repo_digests": [self.digest_ref],
            "current_tag": "mega2-active/alpha/mega2:current",
        }
        self.doc = self.write_manifest()
        self.image_refs = {"mega2": self.ref}
        self.files = [self.base / "linux-storage-only-compose.yml"]
        self.files[0].write_text("services:\n  mega2:\n    image: genedna/mega2:latest\n", encoding="utf-8")

    def write_manifest(self, entry=None, project="alpha", root=None):
        root = self.root if root is None else root
        path = manifest.manifest_path(root)
        if path.exists():
            doc = manifest.load_manifest(path)
        else:
            doc = manifest.new_manifest("dep-1", project, str(root), now="2026-01-01T00:00:00Z")
        doc["pinned_images"] = {"mega2": dict(entry or self.entry)}
        return manifest.sync_manifest_durable(path, doc, fsync_parent=lambda path: None)

    def add_pinned_image(self):
        self.docker.add_image(self.digest_ref, image_id=self.pinned_id)

    def add_current_tag(self, image_id=None):
        tag = manifest.pinned_tag("alpha", "mega2")
        self.docker.add_image(tag, image_id=image_id or self.pinned_id)

    def plan(self, op, refs, **kwargs):
        return manifest.plan_pinned_entry(
            op,
            "alpha",
            self.files,
            ["mega2"],
            refs,
            pull="always",
            authority_root=self.root,
            manifest_doc=self.doc,
            docker=self.docker,
            **kwargs,
        )

    def test_dl120_drift_blocked_before_pull(self):
        self.add_pinned_image()
        self.add_current_tag()
        drifted = {"mega2": "genedna/mega2:v2"}
        with self.assertRaises(manifest.AuthorityError) as caught:
            self.plan("deploy", drifted)
        self.assertEqual(caught.exception.code, "IMAGE_DRIFT_BLOCKED")
        self.assertEqual(tag_or_pull_mutations(self.docker.calls), [])
        with self.assertRaises(manifest.AuthorityError) as regular:
            manifest.plan_regular_entry(
                "start",
                "alpha",
                self.files,
                ["mega2"],
                drifted,
                pull="always",
                authority_root=self.root,
                manifest_doc=self.doc,
                docker=self.docker,
            )
        self.assertEqual(regular.exception.code, "IMAGE_DRIFT_BLOCKED")
        self.assertFalse(any(call[0] == "compose" for call in self.docker.calls))

    @patch.object(updater, "UPDATE_CLI_OPEN", False)
    def test_dl120_blocked_hint_only_accept_image_drift_pre_dl77(self):
        self.add_pinned_image()
        self.add_current_tag()
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.check_image_drift(
                self.doc, {"mega2": "genedna/mega2:v2"}, self.docker, project="alpha", recover_tags=False
            )
        message = str(caught.exception)
        self.assertIn("--accept-image-drift", message)
        self.assertNotIn("update", message.lower())
        self.assertFalse(manifest.update_guidance_enabled())
        hint = manifest.drift_blocked_hint("alpha", "mega2")
        self.assertNotIn("update", hint.lower())
        self.assertIn("--accept-image-drift", hint)
        self.assertNotIn("re-pin", hint.lower())
        parser = manifest._cli_parser()
        with self.assertRaises(SystemExit):
            parser.parse_args(
                [
                    "image-check",
                    "--authority-root",
                    str(self.root),
                    "--project",
                    "alpha",
                    "--config-refs",
                    '{"mega2":"genedna/mega2:v2"}',
                    "--update-enabled",
                ]
            )

    def test_dl120_current_tag_pruned_recovered_from_pinned_image_id(self):
        self.add_pinned_image()
        report = manifest.check_image_drift(self.doc, self.image_refs, self.docker, project="alpha")
        self.assertEqual(report["recovered_tags"], ["mega2"])
        self.assertEqual(report["drift"], [])
        tag = manifest.pinned_tag("alpha", "mega2")
        self.assertEqual(self.docker.images[tag]["Id"], self.pinned_id)
        tag_call = [c for c in self.docker.calls if c[0] == "image" and c[1] == "tag"][0]
        self.assertEqual(tag_call, ("image", "tag", self.pinned_id, tag))
        plan = self.plan("deploy", self.image_refs)
        self.assertEqual(plan["pull_plan"]["cli_pull"], "never")
        self.assertEqual(plan["argv"][plan["argv"].index("--pull") + 1], "never")

    def test_dl120_pinned_image_missing_fail_closed(self):
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.check_image_drift(self.doc, self.image_refs, self.docker, project="alpha")
        self.assertEqual(caught.exception.code, "PINNED_IMAGE_MISSING")
        message = str(caught.exception)
        self.assertIn("docker pull " + self.digest_ref, message)
        self.assertNotIn(":latest", message)
        self.assertEqual(tag_or_pull_mutations(self.docker.calls), [])
        with self.assertRaises(manifest.AuthorityError) as accepted:
            manifest.check_image_drift(
                self.doc,
                self.image_refs,
                self.docker,
                project="alpha",
                accept_image_drift=True,
            )
        self.assertEqual(accepted.exception.code, "PINNED_IMAGE_MISSING")

    def test_dl120_tag_recovery_never_touches_latest(self):
        self.docker.add_image(self.ref, image_id=self.other_id)
        self.add_pinned_image()
        manifest.check_image_drift(self.doc, self.image_refs, self.docker, project="alpha")
        inspected = [call[2] for call in self.docker.calls if call[0] == "image" and call[1] == "inspect"]
        self.assertNotIn(self.ref, inspected)
        for call in self.docker.calls:
            if call[0] == "image" and call[1] == "tag":
                self.assertEqual(call[2], self.pinned_id)
                self.assertEqual(call[3], manifest.pinned_tag("alpha", "mega2"))
                self.assertNotEqual(call[3], self.ref)
                self.assertFalse(call[3].endswith(":latest"))
            if call[0] == "image" and call[1] == "pull":
                self.fail("tag recovery must not pull")
        self.assertEqual(self.docker.images[self.ref]["Id"], self.other_id)

    def test_dl120_current_tag_mismatch_blocked(self):
        self.add_pinned_image()
        self.add_current_tag(image_id=self.other_id)
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.check_image_drift(self.doc, self.image_refs, self.docker, project="alpha")
        self.assertEqual(caught.exception.code, "IMAGE_DRIFT_BLOCKED")
        self.assertIn("--accept-image-drift", str(caught.exception))
        self.assertEqual(tag_or_pull_mutations(self.docker.calls), [])

    def test_dl120_guard_before_pull_entry_ordering(self):
        self.add_pinned_image()
        self.add_current_tag()
        entry = self.plan("rebuild", self.image_refs)
        self.assertEqual(entry["pull_plan"]["cli_pull"], "never")
        self.assertEqual(entry["drift"]["recovered_tags"], [])
        self.assertFalse(any(call[0] == "compose" for call in self.docker.calls))
        # The drift guard runs before the pull plan: a drifted reference never
        # reaches a tag write or a compose call.
        with self.assertRaises(manifest.AuthorityError) as caught:
            self.plan("rebuild", {"mega2": "genedna/mega2:v2"})
        self.assertEqual(caught.exception.code, "IMAGE_DRIFT_BLOCKED")
        self.assertEqual(tag_or_pull_mutations(self.docker.calls), [])

    def test_dl120_unpinned_service_blocked_in_locked_guard(self):
        self.add_pinned_image()
        self.add_current_tag()
        refs = {"mega2": self.ref, "extra": "nginx:stable-alpine"}
        with self.assertRaises(manifest.AuthorityError) as guarded:
            manifest.check_image_drift(
                self.doc, refs, self.docker, project="alpha", authority_root=self.root, recover_tags=False
            )
        # DL-120 refuses with IMAGE_DRIFT_BLOCKED; DL-104 refines the same
        # pre-mutation refusal to UNPINNED_SERVICE_DRIFT. Either code must
        # refuse before any tag, pull or compose mutation.
        self.assertIn(guarded.exception.code, {"IMAGE_DRIFT_BLOCKED", "UNPINNED_SERVICE_DRIFT"})
        self.assertEqual(tag_or_pull_mutations(self.docker.calls), [])
        with self.assertRaises(manifest.AuthorityError) as planned:
            self.plan("start", refs)
        self.assertIn(planned.exception.code, {"IMAGE_DRIFT_BLOCKED", "UNPINNED_SERVICE_DRIFT"})
        self.assertFalse(any(call[0] == "compose" for call in self.docker.calls))
        self.assertEqual([call for call in self.docker.calls if len(call) > 1 and call[1] == "tag"], [])

    def test_dl120_recovery_refuses_restored_tag_with_wrong_image_id(self):
        docker = MisTagDocker(self.other_id)
        docker.add_image(self.digest_ref, image_id=self.pinned_id)
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.check_image_drift(
                self.doc, self.image_refs, docker, project="alpha", authority_root=self.root
            )
        self.assertEqual(caught.exception.code, "PIN_FAILED")
        self.assertIn("does not match the pinned image id", str(caught.exception))
        self.assertEqual([call for call in docker.calls if call and call[0] == "compose"], [])
        self.assertEqual(docker.images[manifest.pinned_tag("alpha", "mega2")]["Id"], self.other_id)

    def test_dl120_image_ref_digest_must_match_resolved_pin_digest(self):
        ref_digest = hexid("ref-digest-mega2")
        broken = {
            "image_ref": "genedna/mega2@sha256:" + ref_digest,
            "image_id": self.pinned_id,
            "digest": "sha256:" + self.digest,
            "digest_ref": "genedna/mega2@sha256:" + self.digest,
            "repo_digests": ["genedna/mega2@sha256:" + self.digest],
            "current_tag": "mega2-active/alpha/mega2:current",
        }
        self.doc = self.write_manifest(broken)
        refs = {"mega2": broken["image_ref"]}
        with self.assertRaises(manifest.AuthorityError) as missing:
            manifest.check_image_drift(self.doc, refs, self.docker, project="alpha")
        self.assertEqual(missing.exception.code, "PIN_METADATA_INVALID")
        self.assertNotIn("docker pull", str(missing.exception))
        self.assertNotIn(self.digest_ref, str(missing.exception))
        self.assertEqual(tag_or_pull_mutations(self.docker.calls), [])
        # With the pinned image id present the same metadata must not permit a tag write.
        self.docker.add_image(broken["digest_ref"], image_id=self.pinned_id)
        with self.assertRaises(manifest.AuthorityError) as present:
            manifest.check_image_drift(self.doc, refs, self.docker, project="alpha")
        self.assertEqual(present.exception.code, "PIN_METADATA_INVALID")
        self.assertEqual([call for call in self.docker.calls if len(call) > 1 and call[1] == "tag"], [])
        self.assertNotIn(manifest.pinned_tag("alpha", "mega2"), self.docker.images)

    def test_dl120_cli_image_check_surface(self):
        parser = manifest._cli_parser()
        args = parser.parse_args(
            [
                "image-check",
                "--authority-root",
                str(self.root),
                "--project",
                "alpha",
                "--config-refs",
                '{"mega2": "genedna/mega2:latest"}',
                "--accept-image-drift",
            ]
        )
        self.assertTrue(args.accept_image_drift)
        self.assertFalse(hasattr(args, "update_enabled"))
        sh = CARD / "scripts" / "deploy_local" / "sh_40_ops.sh"
        script = (
            "source \"$1\"; dl_manifest() { printf 'manifest:%s\\n' \"$*\"; }; "
            "dl_image_check --authority-root /x --project alpha --config-refs '{}'"
        )
        proc = subprocess.run(["bash", "-c", script, "bash", str(sh)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            proc.stdout.strip(), "manifest:image-check --authority-root /x --project alpha --config-refs {}"
        )

    def test_dl120_sha256_prefixed_image_id_compatibility(self):
        sha_id = "sha256:" + self.pinned_id
        self.docker.add_image(self.digest_ref, image_id=sha_id)
        report = manifest.check_image_drift(self.doc, self.image_refs, self.docker, project="alpha")
        self.assertEqual(report["drift"], [])
        self.assertEqual(report["recovered_tags"], ["mega2"])
        status = manifest.deployment_status(self.doc, docker=self.docker, project="alpha")
        self.assertEqual(status["services"]["mega2"]["classification"], "container_missing")

    def test_dl120_accept_reports_config_drift_without_floating_plan(self):
        self.add_pinned_image()
        self.add_current_tag()
        drifted = {"mega2": "genedna/mega2:v2"}
        report = manifest.check_image_drift(
            self.doc, drifted, self.docker, project="alpha", accept_image_drift=True, recover_tags=False
        )
        self.assertEqual(report["drift"][0]["reason"], "config_ref_drift")
        self.assertTrue(report["accept_image_drift"])
        with self.assertRaises(manifest.AuthorityError) as caught:
            self.plan("deploy", drifted, accept_image_drift=True)
        self.assertEqual(caught.exception.code, "IMAGE_DRIFT_BLOCKED")
        self.assertFalse(any(call[0] == "compose" for call in self.docker.calls))

    def test_dl120_recovery_refuses_identity_mismatch_without_tag_writes(self):
        self.add_pinned_image()
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.check_image_drift(
                self.doc,
                self.image_refs,
                self.docker,
                project="beta",
                authority_root=self.root,
                recover_tags=True,
            )
        self.assertEqual(caught.exception.code, "AUTHORITY_CONFLICT")
        self.assertEqual([call for call in self.docker.calls if len(call) > 1 and call[1] == "tag"], [])
        self.assertNotIn(manifest.pinned_tag("beta", "mega2"), self.docker.images)
        self.assertNotIn(manifest.pinned_tag("alpha", "mega2"), self.docker.images)

    def test_dl120_image_check_is_read_only(self):
        self.add_pinned_image()
        report = manifest.check_image_drift(
            self.doc, self.image_refs, self.docker, project="alpha", recover_tags=False
        )
        self.assertEqual(report["recovered_tags"], [])
        self.assertNotIn(manifest.pinned_tag("alpha", "mega2"), self.docker.images)
        self.assertEqual([call for call in self.docker.calls if len(call) > 1 and call[1] == "tag"], [])

    def test_dl120_lost_tag_before_apply_fails_closed(self):
        self.add_pinned_image()
        self.add_current_tag()
        tag = manifest.pinned_tag("alpha", "mega2")
        seen = {"n": 0}

        def hook(args):
            if args == ("image", "inspect", tag):
                seen["n"] += 1
                if seen["n"] >= 2:
                    self.docker.images.pop(tag, None)

        self.docker.on_call = hook
        with self.assertRaises(manifest.AuthorityError) as caught:
            self.plan("deploy", self.image_refs)
        self.assertIn(caught.exception.code, {"IMAGE_DRIFT_BLOCKED", "PINNED_IMAGE_MISSING"})
        self.assertFalse(any(call[0] == "compose" and "up" in call for call in self.docker.calls))
        self.assertFalse(any(call[0] == "compose" and "--pull" in call and "always" in call for call in self.docker.calls))

    def test_dl120_incomplete_pin_metadata_refuses_floating_hint(self):
        broken = dict(self.entry)
        broken.pop("digest_ref")
        broken.pop("digest")
        broken["repo_digests"] = []
        self.doc = self.write_manifest(broken)
        self.add_pinned_image()
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.check_image_drift(self.doc, self.image_refs, self.docker, project="alpha")
        self.assertEqual(caught.exception.code, "PIN_METADATA_INVALID")
        self.assertNotIn("docker pull genedna/mega2:latest", str(caught.exception))
        self.assertEqual([call for call in self.docker.calls if len(call) > 1 and call[1] == "tag"], [])

    def test_dl120_recovery_verifies_inspected_image_id(self):
        broken = dict(self.entry)
        broken["image_id"] = self.ref
        self.doc = self.write_manifest(broken)
        self.docker.add_image(self.ref, image_id=self.other_id)
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.check_image_drift(self.doc, self.image_refs, self.docker, project="alpha")
        self.assertEqual(caught.exception.code, "PIN_METADATA_INVALID")
        self.assertEqual([call for call in self.docker.calls if len(call) > 1 and call[1] == "tag"], [])

    def test_dl120_service_set_mismatch_does_not_unpin(self):
        self.add_pinned_image()
        self.add_current_tag()
        with self.assertRaises(manifest.AuthorityError) as caught:
            self.plan("deploy", {})
        self.assertEqual(caught.exception.code, "IMAGE_DRIFT_BLOCKED")
        self.assertFalse(any("--pull" in call and "always" in call for call in self.docker.calls))

    def test_dl120_unknown_op_rejected_before_tag_recovery(self):
        self.add_pinned_image()
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.plan_pinned_entry(
                "status",
                "alpha",
                self.files,
                ["mega2"],
                self.image_refs,
                pull="always",
                authority_root=self.root,
                manifest_doc=self.doc,
                docker=self.docker,
            )
        self.assertEqual(caught.exception.code, "UNKNOWN_OPERATION")
        self.assertEqual([call for call in self.docker.calls if len(call) > 1 and call[1] == "tag"], [])
        self.assertNotIn(manifest.pinned_tag("alpha", "mega2"), self.docker.images)

    def test_dl120_recovery_rejects_foreign_digest_repository(self):
        broken = dict(self.entry)
        broken["digest_ref"] = "other/repo@sha256:" + self.digest
        self.doc = self.write_manifest(broken)
        with self.assertRaises(manifest.AuthorityError) as caught:
            manifest.check_image_drift(self.doc, self.image_refs, self.docker, project="alpha")
        self.assertEqual(caught.exception.code, "PIN_METADATA_INVALID")
        self.assertNotIn("other/repo", str(caught.exception))
        self.assertEqual(tag_or_pull_mutations(self.docker.calls), [])

    def test_dl120_drift_hints_cover_update_and_repin_wording(self):
        self.add_pinned_image()
        self.assertTrue(manifest.update_guidance_enabled())
        hint = manifest.drift_blocked_hint("alpha", "mega2")
        self.assertIn("deploy-local.sh update", hint)
        self.assertIn("--accept-image-drift", hint)
        self._check_drift_wording(update_open=True)
        with patch.object(updater, "UPDATE_CLI_OPEN", False):
            self._check_drift_wording(update_open=False)

    def _check_drift_wording(self, *, update_open):
        for case, refs, tag_id in (
            ("config", {"mega2": "genedna/mega2:v2"}, self.pinned_id),
            ("service set", {}, self.pinned_id),
            ("redirect", self.image_refs, self.other_id),
        ):
            with self.subTest(case=case, update_open=update_open):
                self.add_current_tag(tag_id)
                with self.assertRaises(manifest.AuthorityError) as caught:
                    manifest.check_image_drift(
                        self.doc, refs, self.docker, project="alpha", recover_tags=False
                    )
                self.assertEqual(caught.exception.code, "IMAGE_DRIFT_BLOCKED")
                message = str(caught.exception)
                self.assertIn("--accept-image-drift", message)
                self.assertNotIn("re-pin", message.lower())
                if case == "service set":
                    self.assertIn("manifest image-check --accept-image-drift", message)
                    self.assertNotIn("update", message.lower())
                elif update_open:
                    self.assertIn("deploy-local.sh update", message)
                else:
                    self.assertNotIn("update", message.lower())

    def test_dl120_tag_lost_after_planning_is_refused(self):
        self.add_pinned_image()
        self.add_current_tag()
        tag = manifest.pinned_tag("alpha", "mega2")
        seen = {"n": 0}

        def hook(args):
            if args == ("image", "inspect", tag):
                seen["n"] += 1
                if seen["n"] >= 3:
                    self.docker.images.pop(tag, None)

        self.docker.on_call = hook
        with self.assertRaises(manifest.AuthorityError) as caught:
            self.plan("deploy", self.image_refs)
        self.assertEqual(caught.exception.code, "IMAGE_DRIFT_BLOCKED")
        self.assertGreaterEqual(seen["n"], 3)
        self.assertFalse(any(call[0] == "compose" and "up" in call for call in self.docker.calls))


DOCKER_SHIM = r'''#!/usr/bin/env python3
import hashlib, json, os, sys
from pathlib import Path

state_path = Path(os.environ["DL120_DOCKER_STATE"])
log_path = Path(os.environ["DL120_DOCKER_LOG"])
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
if args and args[0] == "compose":
    sys.exit(0)
sys.stderr.write("unsupported docker argv: " + " ".join(args) + "\n")
sys.exit(1)
'''


class ShellEntryPointTests(unittest.TestCase):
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
        self.digest = hexid("digest-mega2")
        self.pinned_id = hexid("pin-mega2")
        self.ref = "genedna/mega2:latest"
        self.digest_ref = "genedna/mega2@sha256:" + self.digest
        self.tag = "mega2-active/alpha/mega2:current"
        self.state = self.base / "docker-state.json"
        self.log = self.base / "docker-log.jsonl"
        self.local_auth = self.base / "local-auth"
        self.local_auth.mkdir()
        labels = {
            "com.mega2.deployment_id": "dep-1",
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
                        self.digest_ref: {"Id": self.pinned_id, "RepoTags": [], "RepoDigests": [self.digest_ref]},
                        self.tag: {"Id": self.pinned_id, "RepoTags": [self.tag], "RepoDigests": [self.digest_ref]},
                        self.pinned_id: {"Id": self.pinned_id, "RepoTags": [self.tag], "RepoDigests": [self.digest_ref]},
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
        doc = manifest.new_manifest("dep-1", "alpha", str(self.root), now="2026-01-01T00:00:00Z")
        doc["pinned_images"] = {
            "mega2": {
                "image_ref": self.ref,
                "image_id": self.pinned_id,
                "digest": "sha256:" + self.digest,
                "digest_ref": self.digest_ref,
                "repo_digests": [self.digest_ref],
                "current_tag": self.tag,
            }
        }
        manifest.sync_manifest_durable(manifest.manifest_path(self.root), doc, fsync_parent=lambda path: None)
        override = self.root / "pinned-images-override.yml"
        override.write_text(manifest.render_pinned_override("alpha", ["mega2"]), encoding="utf-8")
        record_dir = self.local_auth / "alpha"
        record_dir.mkdir()
        record = record_dir / ".mega2-authority.json"
        record.write_text(
            json.dumps(
                {
                    "deployment_id": "dep-1",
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
        env["DL120_DOCKER_STATE"] = str(self.state)
        env["DL120_DOCKER_LOG"] = str(self.log)
        env["MEGA2_LOCAL_AUTHORITY_DIR"] = str(self.local_auth)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return env

    def calls(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def run_entry(self, refs, command="start", extra=None):
        argv = [
            "bash",
            str(CARD / "deploy-local.sh"),
            "manifest",
            command,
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
        ]
        if extra:
            argv.extend(extra)
        return subprocess.run(
            argv,
            capture_output=True,
            text=True,
            env=self.env(),
        )

    def test_dl120_shell_entry_point_dispatches(self):
        sh = CARD / "scripts" / "deploy_local" / "sh_40_ops.sh"
        proc = subprocess.run(["bash", str(sh), "manifest", "version"], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["schema_version"], 1)
        refused = subprocess.run(["bash", str(sh), "authority", "bogus"], capture_output=True, text=True)
        self.assertEqual(refused.returncode, 2, refused.stderr)
        self.assertIn("usage:", refused.stderr)
        with tempfile.TemporaryDirectory() as root:
            checked = subprocess.run(
                ["bash", str(sh), "image-check", "--authority-root", root, "--project", "alpha", "--config-refs", "{}"],
                capture_output=True,
                text=True,
            )
        self.assertEqual(checked.returncode, 3, checked.stderr)
        self.assertEqual(json.loads(checked.stdout)["error"]["code"], "AUTHORITY_CONFLICT")

    def test_dl120_bundle_start_blocks_drift_before_compose(self):
        proc = self.run_entry({"mega2": "genedna/mega2:v2"})
        self.assertEqual(proc.returncode, 3, proc.stderr + proc.stdout)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["error"]["code"], "IMAGE_DRIFT_BLOCKED")
        self.assertIn("--accept-image-drift", payload["error"]["message"])
        self.assertIn("deploy-local.sh update", payload["error"]["message"])
        calls = self.calls()
        self.assertFalse(any(call and call[0] == "compose" for call in calls))
        self.assertFalse(any(len(call) > 1 and call[1] == "tag" for call in calls))
        self.assertEqual([call for call in calls if call and call[0] in ("run", "rm")], [])

    def test_dl120_bundle_start_downgrades_matching_pins(self):
        proc = self.run_entry({"mega2": self.ref}, command="rebuild")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["cli_pull"], "never")
        self.assertEqual(payload["argv"][payload["argv"].index("--pull") + 1], "never")
        self.assertIn("--force-recreate", payload["argv"])
        up_calls = [call for call in self.calls() if call and call[0] == "compose" and "up" in call]
        self.assertEqual(len(up_calls), 1)
        self.assertEqual(up_calls[0][up_calls[0].index("--pull") + 1], "never")

    def test_dl120_public_parser_rejects_update_enabled(self):
        proc = subprocess.run(
            [
                "bash",
                str(CARD / "deploy-local.sh"),
                "manifest",
                "image-check",
                "--authority-root",
                str(self.root),
                "--project",
                "alpha",
                "--config-refs",
                json.dumps({"mega2": "genedna/mega2:v2"}),
                "--update-enabled",
            ],
            capture_output=True,
            text=True,
            env=self.env(),
        )
        self.assertNotEqual(proc.returncode, 0)
        combined = proc.stdout + proc.stderr
        self.assertIn("update-enabled", combined)
        self.assertFalse(any(call and call[0] == "compose" for call in self.calls()))

    def test_dl120_cli_accept_image_drift_is_forwarded_and_read_only(self):
        blocked = subprocess.run(
            [
                "bash",
                str(CARD / "deploy-local.sh"),
                "manifest",
                "image-check",
                "--authority-root",
                str(self.root),
                "--project",
                "alpha",
                "--config-refs",
                json.dumps({"mega2": "genedna/mega2:v2"}),
            ],
            capture_output=True,
            text=True,
            env=self.env(),
        )
        self.assertEqual(blocked.returncode, 3, blocked.stderr + blocked.stdout)
        self.assertEqual(json.loads(blocked.stdout)["error"]["code"], "IMAGE_DRIFT_BLOCKED")
        accepted = subprocess.run(
            [
                "bash",
                str(CARD / "deploy-local.sh"),
                "manifest",
                "image-check",
                "--authority-root",
                str(self.root),
                "--project",
                "alpha",
                "--config-refs",
                json.dumps({"mega2": "genedna/mega2:v2"}),
                "--accept-image-drift",
            ],
            capture_output=True,
            text=True,
            env=self.env(),
        )
        self.assertEqual(accepted.returncode, 0, accepted.stderr + accepted.stdout)
        report = json.loads(accepted.stdout)
        self.assertTrue(report["accept_image_drift"])
        self.assertEqual(report["drift"][0]["reason"], "config_ref_drift")
        self.assertEqual(report["recovered_tags"], [])
        self.assertFalse(any(len(call) > 1 and call[1] == "tag" for call in self.calls()))
        self.assertFalse(any(call and call[0] == "compose" for call in self.calls()))

    def test_dl120_cli_accept_preserves_pinned_image_missing(self):
        state = json.loads(self.state.read_text(encoding="utf-8"))
        state["images"] = {
            "nginx:stable-alpine": state["images"]["nginx:stable-alpine"],
        }
        self.state.write_text(json.dumps(state), encoding="utf-8")
        proc = subprocess.run(
            [
                "bash",
                str(CARD / "deploy-local.sh"),
                "manifest",
                "image-check",
                "--authority-root",
                str(self.root),
                "--project",
                "alpha",
                "--config-refs",
                json.dumps({"mega2": self.ref}),
                "--accept-image-drift",
            ],
            capture_output=True,
            text=True,
            env=self.env(),
        )
        self.assertEqual(proc.returncode, 3, proc.stderr + proc.stdout)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["error"]["code"], "PINNED_IMAGE_MISSING")
        self.assertIn("docker pull " + self.digest_ref, payload["error"]["message"])
        self.assertNotIn(":latest", payload["error"]["message"])
        self.assertFalse(any(len(call) > 1 and call[1] == "tag" for call in self.calls()))

    def drop_current_tag(self):
        state = json.loads(self.state.read_text(encoding="utf-8"))
        state["images"].pop(self.tag, None)
        pinned = state["images"].get(self.pinned_id)
        if pinned is not None:
            pinned["RepoTags"] = [item for item in pinned.get("RepoTags", []) if item != self.tag]
        digest_image = state["images"].get(self.digest_ref)
        if digest_image is not None:
            digest_image["RepoTags"] = [item for item in digest_image.get("RepoTags", []) if item != self.tag]
        self.state.write_text(json.dumps(state), encoding="utf-8")

    def test_dl120_bundle_start_restores_pruned_current_before_up(self):
        self.drop_current_tag()
        proc = self.run_entry({"mega2": self.ref})
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        calls = self.calls()
        tag_calls = [call for call in calls if call[:2] == ["image", "tag"]]
        self.assertEqual(tag_calls, [["image", "tag", self.pinned_id, self.tag]])
        up_index = next(index for index, call in enumerate(calls) if call and call[0] == "compose" and "up" in call)
        tag_index = calls.index(tag_calls[0])
        self.assertLess(tag_index, up_index)
        self.assertFalse(any(call and call[-1].endswith(":latest") for call in tag_calls))

    def test_dl120_plan_only_and_image_check_do_not_restore_pruned_tag(self):
        self.drop_current_tag()
        planned = self.run_entry({"mega2": self.ref}, extra=["--plan-only"])
        self.assertEqual(planned.returncode, 0, planned.stderr + planned.stdout)
        payload = json.loads(planned.stdout)
        self.assertEqual(payload["recoverable_tags"], ["mega2"])
        self.assertTrue(payload["plan_only"])
        checked = subprocess.run(
            [
                "bash",
                str(CARD / "deploy-local.sh"),
                "manifest",
                "image-check",
                "--authority-root",
                str(self.root),
                "--project",
                "alpha",
                "--config-refs",
                json.dumps({"mega2": self.ref}),
            ],
            capture_output=True,
            text=True,
            env=self.env(),
        )
        self.assertEqual(checked.returncode, 0, checked.stderr + checked.stdout)
        report = json.loads(checked.stdout)
        self.assertEqual(report["recoverable_tags"], ["mega2"])
        self.assertEqual(report["recovered_tags"], [])
        self.assertFalse(any(call[:2] == ["image", "tag"] for call in self.calls()))
        state = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertNotIn(self.tag, state["images"])

    def test_dl120_missing_anchor_does_not_mask_config_drift(self):
        state = json.loads(self.state.read_text(encoding="utf-8"))
        state["containers"] = {}
        state["images"].pop("nginx:stable-alpine", None)
        self.state.write_text(json.dumps(state), encoding="utf-8")
        proc = self.run_entry({"mega2": "genedna/mega2:v2"})
        self.assertEqual(proc.returncode, 3, proc.stderr + proc.stdout)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["error"]["code"], "IMAGE_DRIFT_BLOCKED")
        self.assertNotEqual(payload["error"]["code"], "ANCHOR_IMAGE_UNSUPPORTED")
        self.assertEqual([call for call in self.calls() if call and call[0] in ("run", "rm")], [])

    def test_dl120_accept_image_check_reports_removed_service(self):
        proc = subprocess.run(
            [
                "bash",
                str(CARD / "deploy-local.sh"),
                "manifest",
                "image-check",
                "--authority-root",
                str(self.root),
                "--project",
                "alpha",
                "--config-refs",
                "{}",
                "--accept-image-drift",
            ],
            capture_output=True,
            text=True,
            env=self.env(),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        report = json.loads(proc.stdout)
        self.assertEqual(report["missing"], ["mega2"])
        self.assertEqual(report["drift"], [])

    def test_dl120_bundle_start_blocks_unpinned_service(self):
        proc = self.run_entry({"mega2": self.ref, "extra": "nginx:stable-alpine"})
        self.assertEqual(proc.returncode, 3, proc.stderr + proc.stdout)
        payload = json.loads(proc.stdout)
        self.assertIn(payload["error"]["code"], {"IMAGE_DRIFT_BLOCKED", "UNPINNED_SERVICE_DRIFT"})
        calls = self.calls()
        self.assertFalse(any(call and call[0] == "compose" for call in calls))
        self.assertFalse(any(len(call) > 1 and call[1] == "tag" for call in calls))
        self.assertEqual([call for call in calls if call and call[0] in ("run", "rm")], [])

    def test_dl120_cli_accept_image_drift_is_forwarded_to_ops_entry(self):
        blocked = self.run_entry({"mega2": "genedna/mega2:v2"}, command="start")
        self.assertEqual(blocked.returncode, 3, blocked.stderr + blocked.stdout)
        self.assertEqual(json.loads(blocked.stdout)["error"]["code"], "IMAGE_DRIFT_BLOCKED")
        self.assertEqual([call for call in self.calls() if call and call[0] in ("run", "rm")], [])
        # Hard-coding the forwarded flag to False would keep that pre-lock
        # refusal. With the flag the entry must pass the pre-lock guard and
        # start the authority lock container.
        before = len(self.calls())
        self.run_entry({"mega2": "genedna/mega2:v2"}, command="start", extra=["--accept-image-drift"])
        forwarded = self.calls()[before:]
        self.assertTrue(any(call and call[0] == "run" for call in forwarded), forwarded)
        self.assertFalse(any(call and call[0] == "compose" and "always" in call for call in forwarded))
        self.assertFalse(
            any(
                len(call) > 3 and call[:2] == ["image", "tag"] and call[3].endswith(":latest")
                for call in forwarded
            )
        )


if __name__ == "__main__":
    unittest.main()
