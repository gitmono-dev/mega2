"""DL-76: generation bump, re-sign, dir-sync roll-forward and pin steady state."""
import hashlib
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import backup_restore as br
from deploy_local.py import manifest as mf

PIN_IMAGES = {
    "mega2": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "rustfs": "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
}
PIN_LOCK = {
    "apply_order": ["project"],
    "preimage": {"project": {"public_connect": True}},
}


def manifest_doc(root, **overrides):
    document = {
        "schema_version": 1,
        "project": "mega2",
        "deployment_id": "dep-0001",
        "authority_root": str(root),
        "generation": 3,
        "authority_tx_id": 3,
        "challenge_state": "clean",
        "pinned_images": {},
    }
    document.update(overrides)
    return document


def write_manifest(root, **overrides):
    path = Path(root) / "deployment-manifest.json"
    path.write_text(json.dumps(manifest_doc(root, **overrides), ensure_ascii=False), encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def container_doc(name, image_id, service=None):
    return {
        "Name": "/" + name,
        "Id": "cid-" + name,
        "Image": image_id,
        "Config": {
            "Image": "mega2:" + (service or name),
            "Labels": {"com.docker.compose.service": service or name},
        },
        "State": {"Status": "running", "Running": True, "ExitCode": 0, "StartedAt": "2026-12-17T00:00:00Z"},
        "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"}},
        "RestartCount": 0,
    }


class FakeDocker:
    def __init__(self, fail_tag_on=None):
        self.tags = {}
        self.calls = []
        self.fail_tag_on = fail_tag_on
        self.tag_failures = 0

    def run(self, argv):
        argv = [str(part) for part in argv]
        self.calls.append(argv)
        if argv[0] == "tag":
            if self.fail_tag_on and argv[2] == self.fail_tag_on and self.tag_failures == 0:
                self.tag_failures += 1
                return 1, "", "tag failed"
            self.tags[argv[2]] = argv[1]
            return 0, "", ""
        return 1, "", "unsupported"


def pin_fence(tx_id):
    containers = [
        container_doc("mega2-mega2-1", PIN_IMAGES["mega2"], service="mega2"),
        container_doc("mega2-rustfs", PIN_IMAGES["rustfs"], service="rustfs"),
    ]
    return br.restore_fence_document(
        tx_id, containers, PIN_LOCK, expected_services=["mega2-mega2-1", "mega2-rustfs"]
    )


def clone_ok(tx_id):
    return {
        "ready": True,
        "tx_id": tx_id,
        "services": ["mega2", "rustfs"],
        "probes": [{"name": "http.health", "ok": True}],
        "outbox_unchanged": True,
        "temp_stack_removed": True,
        "image_ids": dict(PIN_IMAGES),
    }


def cutover(root, manifest, tx_id, docker=None, **overrides):
    args = {
        "authority_root": root,
        "mega2_root": Path(root) / "var-lib-mega2",
        "manifest_path": manifest,
        "manifest_document": manifest_doc(root),
        "fence_state": pin_fence(tx_id),
        "tx_id": tx_id,
        "image_ids": dict(PIN_IMAGES),
        "clone_evidence": clone_ok(tx_id),
    }
    args.update(overrides)
    if "clone_evidence" not in overrides:
        args["clone_evidence"]["image_ids"] = dict(args["image_ids"])
    if args["fence_state"] is not None:
        fence_path = br.restore_fence_state_path(root)
        if fence_path.exists() and json.loads(fence_path.read_text(encoding="utf-8")).get("tx_id") != tx_id:
            fence_path.unlink()
        br.open_restore_fence_state(root, args["fence_state"])
    Path(args["mega2_root"]).mkdir(exist_ok=True)
    return br.commit_restore_cutover(docker or FakeDocker(), **args)


class CutoverCommitTests(unittest.TestCase):
    def test_dl76_cutover_commit_bumps_the_generation_durably(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_manifest(tmp, generation=2)
            report = cutover(tmp, manifest, "tx-gen", manifest_document=manifest_doc(tmp, generation=9))
            self.assertEqual(report["generation"], 3)
            self.assertTrue(report["bumped"])
            stored = json.loads(manifest.read_text(encoding="utf-8"))
            self.assertEqual(stored["generation"], 3)
            self.assertGreater(stored["authority_tx_id"], 3)
            self.assertEqual(stored["pinned_images"]["mega2"]["image_id"], PIN_IMAGES["mega2"])
            self.assertEqual(stat.S_IMODE(os.stat(manifest).st_mode), 0o600)
            self.assertFalse(mf.pending_sync(manifest))
            self.assertEqual(report["active_tags"]["mega2"], "mega2-active/mega2/mega2:current")
            self.assertNotIn("mega2-mega2-1", json.dumps(report["active_tags"]))
            self.assertNotIn("mega2-rustfs", json.dumps(report["active_tags"]))
            override = Path(tmp) / "pinned-images-override.yml"
            self.assertTrue(override.is_file())
            self.assertIn("pull_policy: never", override.read_text(encoding="utf-8"))

    def test_dl76_cutover_commit_resigns_the_authority_artifact(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_manifest(tmp, description="部署")
            report = cutover(
                tmp, manifest, "tx-sign",
                manifest_document=manifest_doc(tmp, description="部署"),
            )
            artifact = Path(tmp) / "var-lib-mega2" / br.AUTHORITY_ARTIFACT
            signed = json.loads(artifact.read_text(encoding="utf-8"))
            self.assertEqual(signed["schema"], mf.AUTHORITY_SIGNATURE_SCHEMA)
            self.assertEqual(signed["generation"], 4)
            self.assertEqual(signed["manifest_sha256"], hashlib.sha256(manifest.read_bytes()).hexdigest())
            self.assertEqual(report["manifest_sha256"], signed["manifest_sha256"])
            self.assertEqual(stat.S_IMODE(os.stat(artifact).st_mode), 0o600)
            self.assertIn("部署".encode("utf-8"), manifest.read_bytes())

    def test_dl76_cutover_commit_cleans_old_generation_residue(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_manifest(tmp)
            mega2_root = Path(tmp) / "var-lib-mega2"
            mega2_root.mkdir()
            stale = [mega2_root / (br.AUTHORITY_ARTIFACT + ".gen%d" % number) for number in (2, 3)]
            for path in stale:
                path.write_text("{}\n", encoding="utf-8")
            future = mega2_root / (br.AUTHORITY_ARTIFACT + ".gen9")
            future.write_text("{}\n", encoding="utf-8")
            report = cutover(tmp, manifest, "tx-clean")
            self.assertEqual(sorted(report["residue_removed"]), sorted(str(path) for path in stale))
            self.assertTrue(future.is_file())
            self.assertFalse(stale[0].exists())

    def test_dl76_dir_sync_failure_rolls_forward_without_bumping_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_manifest(tmp)
            before = manifest.read_bytes()

            def broken_sync(directory):
                raise OSError("simulated parent directory sync failure")

            with self.assertRaises(mf.ManifestSyncError):
                cutover(tmp, manifest, "tx-sync", dir_sync=broken_sync)
            self.assertTrue(mf.pending_sync(manifest))
            self.assertEqual(json.loads(manifest.read_text(encoding="utf-8"))["generation"], 4)
            self.assertNotEqual(manifest.read_bytes(), before)
            rolled = br.roll_forward_manifest_commit(manifest, tx_id="tx-sync")
            self.assertTrue(rolled["rolled_forward"])
            self.assertEqual(rolled["generation"], 4)
            self.assertTrue((Path(tmp) / br.CUTOVER_PROGRESS_NAME).is_file())
            again = cutover(tmp, manifest, "tx-sync", manifest_document=mf.load_manifest(manifest))
            self.assertEqual(again["generation"], 4)
            self.assertFalse(again["bumped"])
            self.assertFalse(mf.pending_sync(manifest))
            self.assertEqual(json.loads(manifest.read_text(encoding="utf-8"))["generation"], 4)
            artifact = Path(tmp) / "var-lib-mega2" / br.AUTHORITY_ARTIFACT
            self.assertEqual(json.loads(artifact.read_text(encoding="utf-8"))["generation"], 4)
            self.assertTrue((Path(tmp) / "pinned-images-override.yml").is_file())

    def test_dl76_pending_marker_before_replace_does_not_report_the_old_generation(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_manifest(tmp)
            original = manifest.read_text(encoding="utf-8")

            def fail_replace(src, dst):
                raise OSError("simulated replace failure")

            with self.assertRaises(mf.ManifestSyncError):
                mf.commit_generation(
                    manifest, manifest_doc(tmp), replace=fail_replace, tx_id="tx-old",
                    candidate_sha256="abc",
                )
            self.assertTrue(mf.pending_sync(manifest))
            self.assertEqual(manifest.read_text(encoding="utf-8"), original)
            retried = mf.commit_generation(
                manifest, manifest_doc(tmp, description="restored"), tx_id="tx-old",
                candidate_sha256="abc",
            )
            self.assertTrue(retried["bumped"])
            self.assertEqual(retried["generation"], 4)
            stored = json.loads(manifest.read_text(encoding="utf-8"))
            self.assertEqual(stored["generation"], 4)
            self.assertEqual(stored["description"], "restored")

    def test_dl76_unrelated_pending_marker_does_not_activate_the_old_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_manifest(tmp)
            (Path(tmp) / ".manifest-sync-pending").write_text("pending\n", encoding="utf-8")
            report = cutover(
                tmp, manifest, "tx-other",
                manifest_document=manifest_doc(tmp, description="new-cutover"),
            )
            self.assertEqual(report["generation"], 4)
            self.assertTrue(report["bumped"])
            stored = json.loads(manifest.read_text(encoding="utf-8"))
            self.assertEqual(stored["description"], "new-cutover")
            self.assertEqual(stored["generation"], 4)

    def test_dl76_tag_failure_retry_keeps_the_same_generation(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_manifest(tmp)
            docker = FakeDocker(fail_tag_on="mega2-active/mega2/rustfs:current")
            with self.assertRaises(br.BackupError) as caught:
                cutover(tmp, manifest, "tx-tag", docker=docker)
            self.assertEqual(caught.exception.code, "ACTIVE_TAG_FAILED")
            self.assertEqual(json.loads(manifest.read_text(encoding="utf-8"))["generation"], 4)
            again = cutover(tmp, manifest, "tx-tag", docker=docker)
            self.assertEqual(again["generation"], 4)
            self.assertFalse(again["bumped"])
            self.assertEqual(docker.tags["mega2-active/mega2/mega2:current"], PIN_IMAGES["mega2"])
            self.assertEqual(docker.tags["mega2-active/mega2/rustfs:current"], PIN_IMAGES["rustfs"])

    def test_dl76_cutover_commit_never_rewrites_the_shared_latest(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_manifest(tmp)
            docker = FakeDocker()
            report = cutover(tmp, manifest, "tx-latest", docker=docker)
            self.assertFalse(report["shared_latest_touched"])
            for call in docker.calls:
                self.assertEqual(call[0], "tag")
                self.assertTrue(call[2].startswith("mega2-active/"))
                self.assertNotIn("latest", " ".join(call))
            before = manifest.read_bytes()
            with self.assertRaises(br.BackupError) as caught:
                cutover(
                    tmp, manifest, "tx-latest-2", docker=docker,
                    image_ids={"mega2": "mega2:latest", "rustfs": PIN_IMAGES["rustfs"]},
                    fence_state=pin_fence("tx-latest-2"),
                    clone_evidence=clone_ok("tx-latest-2"),
                )
            self.assertEqual(caught.exception.code, "SHARED_LATEST_MUTATION")
            self.assertEqual(manifest.read_bytes(), before)
            self.assertEqual(json.loads(manifest.read_text(encoding="utf-8"))["generation"], 4)

    def test_dl76_rejects_incomplete_or_unverified_cutover_before_mutation(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_manifest(tmp)
            before = manifest.read_bytes()
            with self.assertRaises(br.BackupError) as missing_fence:
                cutover(tmp, manifest, "tx-fence", fence_state=None)
            self.assertEqual(missing_fence.exception.code, "CUTOVER_FENCE_REQUIRED")
            with self.assertRaises(br.BackupError) as missing_clone:
                cutover(tmp, manifest, "tx-clone", clone_evidence={"ready": False, "tx_id": "tx-clone"})
            self.assertEqual(missing_clone.exception.code, "VERIFY_CLONE_REQUIRED")
            with self.assertRaises(br.BackupError) as empty:
                cutover(tmp, manifest, "tx-empty", image_ids={})
            self.assertEqual(empty.exception.code, "SHARED_LATEST_MUTATION")
            with self.assertRaises(br.BackupError) as mutable:
                cutover(
                    tmp, manifest, "tx-mut",
                    image_ids={"mega2": "genedna/mega2:v1", "rustfs": PIN_IMAGES["rustfs"]},
                )
            self.assertEqual(mutable.exception.code, "SHARED_LATEST_MUTATION")
            self.assertEqual(manifest.read_bytes(), before)
            self.assertFalse((Path(tmp) / "pinned-images-override.yml").exists())

    def test_dl76_active_current_tags_are_reset_to_the_final_image_id(self):
        docker = FakeDocker()
        report = br.reset_active_current_tags(docker, "mega2", PIN_IMAGES)
        self.assertEqual(report["tags"]["mega2"], "mega2-active/mega2/mega2:current")
        self.assertEqual(docker.tags["mega2-active/mega2/rustfs:current"], PIN_IMAGES["rustfs"])
        self.assertFalse(report["shared_latest_touched"])

    def test_dl76_pinned_override_anchors_pull_policy_never(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = br.write_pinned_images_override(tmp, PIN_IMAGES)
            path = Path(tmp) / "pinned-images-override.yml"
            self.assertEqual(report["mode"], 0o600)
            text = path.read_text(encoding="utf-8")
            self.assertEqual(text.count("pull_policy: never"), 2)
            self.assertNotIn(":latest", text)

    def test_dl76_full_existing_pin_set_and_website_bypass_survive_cutover(self):
        with tempfile.TemporaryDirectory() as tmp:
            website_entry = {
                "image_ref": "genedna/megaui-db-init:latest",
                "image_id": "sha256:" + "d" * 64,
                "digest": "sha256:" + "d" * 64,
                "digest_ref": "genedna/megaui-db-init@sha256:" + "d" * 64,
                "repo_digests": ["genedna/megaui-db-init@sha256:" + "d" * 64],
                "current_tag": "mega2-active/mega2/website-db-init:current",
            }
            manifest = write_manifest(tmp, pinned_images={"website-db-init": website_entry})
            mf.write_pinned_override(
                tmp, "mega2", {"website-db-init": website_entry}, bypass_website_db_init=True
            )
            report = cutover(tmp, manifest, "tx-full-pins")
            stored = json.loads(manifest.read_text(encoding="utf-8"))
            self.assertEqual(stored["pinned_images"]["website-db-init"], website_entry)
            for service in ("mega2", "rustfs"):
                entry = stored["pinned_images"][service]
                self.assertEqual(entry["digest"], PIN_IMAGES[service])
                self.assertEqual(entry["repo_digests"], [entry["digest_ref"]])
                self.assertEqual(entry["current_tag"], "mega2-active/mega2/%s:current" % service)
            text = (Path(tmp) / br.PINNED_OVERRIDE_NAME).read_text(encoding="utf-8")
            self.assertIn("mega2-active/mega2/mega2:current", text)
            self.assertIn("mega2-active/mega2/rustfs:current", text)
            self.assertIn("website-db-init:", text)
            self.assertIn("env_file: !override []", text)
            self.assertIn("environment: !override {}", text)
            self.assertNotIn("image: sha256:", text)
            self.assertEqual(report["pinned_override"]["services"], ["mega2", "rustfs", "website-db-init"])

    def test_dl76_invalid_candidate_leaves_no_progress_or_manifest_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_manifest(tmp)
            before = manifest.read_bytes()
            for candidate in (
                {key: value for key, value in manifest_doc(tmp).items() if key != "schema_version"},
                manifest_doc(tmp, db_password="plaintext"),
            ):
                with self.subTest(candidate=candidate):
                    with self.assertRaises(br.BackupError):
                        cutover(tmp, manifest, "tx-invalid", manifest_document=candidate)
                    self.assertEqual(manifest.read_bytes(), before)
                    self.assertFalse((Path(tmp) / br.CUTOVER_PROGRESS_NAME).exists())

    def test_dl76_foreign_authority_fields_are_refused_and_disk_state_is_retained(self):
        with tempfile.TemporaryDirectory() as tmp:
            grant = {"id": "grant-1"}
            manifest = write_manifest(tmp, challenge_state="REVOKED", active_grant=grant)
            before = manifest.read_bytes()
            with self.assertRaises(br.BackupError) as foreign:
                cutover(
                    tmp, manifest, "tx-foreign",
                    manifest_document=manifest_doc(tmp, project="other", authority_root=str(Path(tmp) / "other")),
                )
            self.assertEqual(foreign.exception.code, "CUTOVER_DEPLOYMENT_MISMATCH")
            self.assertEqual(manifest.read_bytes(), before)
            cutover(tmp, manifest, "tx-state", manifest_document=manifest_doc(tmp, challenge_state="clean"))
            stored = json.loads(manifest.read_text(encoding="utf-8"))
            self.assertEqual(stored["challenge_state"], "REVOKED")
            self.assertEqual(stored["active_grant"], grant)

    def test_dl76_completed_retry_is_read_only_after_a_later_repin(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_manifest(tmp)
            docker = FakeDocker()
            cutover(tmp, manifest, "tx-readonly", docker=docker)
            later = "sha256:" + "c" * 64
            stored = json.loads(manifest.read_text(encoding="utf-8"))
            stored["pinned_images"]["mega2"]["image_id"] = later
            manifest.write_text(json.dumps(stored), encoding="utf-8")
            docker.tags["mega2-active/mega2/mega2:current"] = later
            calls_before = list(docker.calls)
            override_before = (Path(tmp) / br.PINNED_OVERRIDE_NAME).read_bytes()
            report = cutover(tmp, manifest, "tx-readonly", docker=docker)
            self.assertEqual(report["generation"], 4)
            self.assertEqual(docker.calls, calls_before)
            self.assertEqual(docker.tags["mega2-active/mega2/mega2:current"], later)
            self.assertEqual((Path(tmp) / br.PINNED_OVERRIDE_NAME).read_bytes(), override_before)

    def test_dl76_new_writer_uses_the_latest_committed_generation(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_manifest(tmp)
            cutover(tmp, manifest, "tx-A")
            newer = dict(PIN_IMAGES, mega2="sha256:" + "c" * 64)
            docker = FakeDocker()
            report = cutover(tmp, manifest, "tx-B", docker=docker, image_ids=newer)
            self.assertEqual(report["generation"], 5)
            self.assertEqual(json.loads(manifest.read_text(encoding="utf-8"))["pinned_images"]["mega2"]["image_id"], newer["mega2"])
            self.assertEqual(docker.tags["mega2-active/mega2/mega2:current"], newer["mega2"])

    def test_dl76_cleanup_follows_override_and_directory_sync_retries(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_manifest(tmp)
            mega2_root = Path(tmp) / "var-lib-mega2"
            mega2_root.mkdir(mode=0o755)
            os.chmod(mega2_root, 0o755)
            stale = mega2_root / (br.AUTHORITY_ARTIFACT + ".gen3")
            stale.write_text("{}\n", encoding="utf-8")
            real_sync = br._fsync_directory
            calls = []

            def fail_once(path):
                calls.append(Path(path))
                if len(calls) == 1:
                    raise OSError("sync failed")
                return real_sync(path)

            with mock.patch.object(br, "_fsync_directory", side_effect=fail_once):
                with self.assertRaises(OSError):
                    cutover(tmp, manifest, "tx-clean-sync")
                self.assertTrue((Path(tmp) / br.PINNED_OVERRIDE_NAME).is_file())
                progress = json.loads((Path(tmp) / br.CUTOVER_PROGRESS_NAME).read_text(encoding="utf-8"))
                self.assertNotEqual(progress["phase"], "done")
                report = cutover(tmp, manifest, "tx-clean-sync")
            self.assertEqual(report["generation"], 4)
            self.assertFalse(stale.exists())
            self.assertEqual(stat.S_IMODE(mega2_root.stat().st_mode), 0o755)
            self.assertEqual(calls, [mega2_root, mega2_root])

    def test_dl76_persisted_fence_and_complete_clone_evidence_are_mandatory(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_manifest(tmp)
            root = Path(tmp)
            mega2_root = root / "var-lib-mega2"
            mega2_root.mkdir()
            with self.assertRaises(br.BackupError) as missing:
                br.commit_restore_cutover(
                    FakeDocker(),
                    authority_root=root,
                    mega2_root=mega2_root,
                    manifest_path=manifest,
                    manifest_document=manifest_doc(root),
                    fence_state=pin_fence("tx-unpersisted"),
                    tx_id="tx-unpersisted",
                    image_ids=dict(PIN_IMAGES),
                    clone_evidence=clone_ok("tx-unpersisted"),
                )
            self.assertEqual(missing.exception.code, "RESTORE_FENCE_STATE_MISSING")
            for field in ("probes", "outbox_unchanged", "temp_stack_removed", "services"):
                with self.subTest(field=field):
                    evidence = clone_ok("tx-evidence")
                    evidence.pop(field)
                    with self.assertRaises(br.BackupError) as incomplete:
                        cutover(tmp, manifest, "tx-evidence", clone_evidence=evidence)
                    self.assertEqual(incomplete.exception.code, "VERIFY_CLONE_REQUIRED")

    def test_dl76_restore_cli_entry_stays_closed(self):
        err = io.StringIO()
        out = io.StringIO()
        self.assertFalse(br.RESTORE_CLI_OPEN)
        code = br.restore_cli(
            ["--non-interactive", "restore", "--confirm-destroy", "/nonexistent.tar.gz"], out=out, err=err
        )
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "RESTORE_NOT_YET_ENABLED")
        self.assertEqual(out.getvalue(), "")
