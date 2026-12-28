"""DL-76: generation bump, re-sign, dir-sync roll-forward and pin steady state."""
import ast
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import backup_restore as br
from tests.test_backup_fence_and_isolation import attach_authority
from tests.test_restore_clone_and_cutover import CloneServer
from deploy_local.py import manifest as mf

PIN_IMAGES = {
    "mega2": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "rustfs": "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
}
PIN_LOCK = {
    "maintenance_db": "postgres",
    "apply_order": ["project"],
    "preimage": {"project": {"public_connect": True, "role_connect": {"mega2_app": False}}},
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
        "RepoDigests": ["mega2@sha256:" + "c" * 64],
        "rollback_tag": "mega2-rollback/mega2/%s:tx-seed" % name,
        "rendered_compose_sha256": "d" * 64,
        "State": {"Status": "running", "Running": True, "ExitCode": 0, "StartedAt": "2026-12-17T00:00:00Z"},
        "HostConfig": {"RestartPolicy": {"Name": "unless-stopped", "MaximumRetryCount": 0}},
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
        with mock.patch.object(br, "RESTORE_CLI_OPEN", False):
            code = br.restore_cli(
                ["--non-interactive", "restore", "--confirm-destroy", "/nonexistent.tar.gz"], out=out, err=err
            )
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "RESTORE_NOT_YET_ENABLED")
            self.assertEqual(out.getvalue(), "")
        self.assertTrue(br.RESTORE_CLI_OPEN)


IDENTITY_DOC = {
    "schema": br.PG_IDENTITY_SCHEMA,
    "captured_at": "2026-12-17T00:00:00Z",
    "system_identifier": "7300000000000000001",
    "has_mst2_physical_identity_binding": True,
    "databases": {
        "project": {
            "datname": "project",
            "oid": 16391,
            "database_oid": 16391,
            "namespace_database_oid": 16391,
            "namespace_database_name": "project",
            "source_fingerprint": "af" * 32,
            "system_identifier": "7300000000000000001",
            "mst2_metadata_namespace": True,
            "mst2_metadata_family_identity": True,
            "has_mst2_physical_identity_binding": True,
        }
    },
}
IDENTITY_WITHOUT_BINDING = json.loads(json.dumps(IDENTITY_DOC))
IDENTITY_WITHOUT_BINDING["has_mst2_physical_identity_binding"] = False
IDENTITY_WITHOUT_BINDING["databases"]["project"].update({
    "mst2_metadata_namespace": False,
    "mst2_metadata_family_identity": False,
    "has_mst2_physical_identity_binding": False,
})
IDENTITY_TWO_DB = json.loads(json.dumps(IDENTITY_DOC))
IDENTITY_TWO_DB["databases"]["analytics"] = {
    "datname": "analytics",
    "oid": 16392,
    "database_oid": 16392,
    "namespace_database_oid": 16392,
    "namespace_database_name": "analytics",
    "source_fingerprint": "bf" * 32,
    "system_identifier": "7300000000000000001",
    "mst2_metadata_namespace": True,
    "mst2_metadata_family_identity": True,
    "has_mst2_physical_identity_binding": True,
}
REBIND_HELP = (
    "Usage: mega2 service rebind-storage-identity\n"
    "  --database-url-fd FD\n"
    "  --target-server-address HOST\n"
    "  --target-server-port PORT\n"
    "  --expected-identity-json JSON\n"
    "  --mode rebind|verify-only\n"
)
CLONE_ADDRESS = "127.0.0.1"
CLONE_PORT = 15432
PRODUCTION_ADDRESS = "mega2.internal"
PRODUCTION_PORT = 5432
DUMP_TEXT = "-- PostgreSQL database dump\nCREATE TABLE t (a int);\n"
RESTORED_IMAGES = {
    "mega2": "sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
    "rustfs": "sha256:dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd",
}
OLD_IMAGES = {
    "mega2": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "rustfs": "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
}


# What the clone runs besides the restored services; never part of the pin set.
CLONE_DEPENDENCIES = {"postgres": "sha256:" + "e" * 64, "redis": "sha256:" + "f" * 64}


class FullDocker:
    def __init__(self, images=None):
        images = dict(images or PIN_IMAGES)
        self.containers = {
            "mega2-mega2-1": container_doc("mega2-mega2-1", images["mega2"], service="mega2"),
            "mega2-rustfs": container_doc("mega2-rustfs", images["rustfs"], service="rustfs"),
        }
        self.images = set(images.values()) | set(PIN_IMAGES.values()) | set(RESTORED_IMAGES.values())
        self.tags = {}
        self.calls = []
        self.started = []
        self.running_services = set()
        self.fail_second_rm_once = False
        self.rm_attempts = 0
        self.pinned_images = dict(PIN_IMAGES)
        self.images |= set(CLONE_DEPENDENCIES.values())
        self.references = {}
        self.clone = CloneServer()
        self.clone.http = FullTransport()

    def run(self, argv, *, input=None):
        argv = [str(part) for part in argv]
        self.calls.append(argv)
        special = self.clone.reply(argv, input)
        if special is not None:
            return special
        command = argv[0]
        if command in ("inspect", "update", "stop", "start"):
            argv = list(argv)
            argv[-1] = next((name for name, doc in self.containers.items()
                             if doc["Id"] == argv[-1]), argv[-1])
        if command == "inspect" and len(argv) == 2:
            if argv[1] in self.containers:
                return 0, json.dumps([self.containers[argv[1]]]), ""
            return 1, "", "no such container: %s" % argv[1]
        if command == "tag":
            self.tags[argv[2]] = argv[1]
            self.images.add(argv[1])
            return 0, "", ""
        if command == "update":
            name = argv[-1]
            spec = argv[1].split("=", 1)[1]
            policy, _, retry = spec.partition(":")
            restart = self.containers[name]["HostConfig"].setdefault("RestartPolicy", {})
            restart["Name"] = policy
            if retry:
                restart["MaximumRetryCount"] = int(retry)
            return 0, "", ""
        if command == "stop":
            state = self.containers[argv[-1]]["State"]
            state["Running"] = False
            state["Status"] = "exited"
            return 0, "", ""
        if command == "start":
            state = self.containers[argv[-1]]["State"]
            state["Running"] = True
            state["Status"] = "running"
            self.started.append(argv[-1])
            return 0, "", ""
        if command == "image" and argv[1] == "inspect":
            ref = argv[2]
            if ref in self.tags:
                return 0, json.dumps([{"Id": self.tags[ref]}]), ""
            if ref in self.references:
                return 0, json.dumps([{"Id": self.references[ref]}]), ""
            if ref in self.images:
                return 0, json.dumps([{"Id": ref}]), ""
            return 1, "", "no such image"
        if command == "image" and argv[1] == "rm":
            self.rm_attempts += 1
            if self.fail_second_rm_once and self.rm_attempts == 2:
                return 1, "", "temporary removal failure"
            if argv[2] not in self.tags and argv[2] not in self.images:
                return 1, "", "No such image: %s" % argv[2]
            self.tags.pop(argv[2], None)
            self.images.discard(argv[2])
            return 0, "", ""
        if command == "compose":
            if "up" in argv:
                names = []
                skip_next = 0
                for token in argv[argv.index("up") + 1:]:
                    if skip_next:
                        skip_next -= 1
                        continue
                    if token == "--pull":
                        skip_next = 1
                        continue
                    if token.startswith("-"):
                        continue
                    names.append(token)
                if "--no-start" in argv:
                    for name in names:
                        service = {"mega2": "mega2-mega2-1", "rustfs": "mega2-rustfs"}.get(name, name)
                        if service in self.containers:
                            if "--force-recreate" in argv:
                                self.containers[service]["Id"] += "-rebuilt"
                            self.containers[service]["State"]["Running"] = False
                            self.containers[service]["State"]["Status"] = "exited"
                            pinned = self.pinned_images.get(name) or self.pinned_images.get(service)
                            if pinned:
                                self.containers[service]["Image"] = pinned
                                self.images.add(pinned)
                else:
                    self.running_services.update(names)
            if "ps" in argv:
                if "-f" not in argv:
                    return 1, "", "no configuration file"
                return 0, "\n".join(sorted(self.running_services)), ""
            if "down" in argv:
                self.running_services.clear()
            return 0, "", ""
        return 1, "", "unsupported command: %s" % command


class _ReadonlyClient:
    def query(self, sql, params=()):
        return [{"ok": True, "matched": True, "readonly": True}]


class FullPg:
    def __init__(self, oids=None):
        self.queries = []
        self.executed = []
        self.server_address = CLONE_ADDRESS
        self.server_port = CLONE_PORT
        self.oids = dict(oids or {"project": 16391})
        self.current_db = "project"
        self.prepared_pending = 0
        self.queried_databases = []

    def query(self, sql, params=()):
        self.queries.append((sql, tuple(params)))
        if sql == br.SQL_CATALOG_CURRENT_DB_SQL:
            return [{"datname": self.current_db}]
        if "has_database_privilege" in sql:
            return [{"role": role, "db": database, "ok": False}
                    for role in params[0] for database in params[1]]
        if "rolcreaterole" in sql or "pg_signal_backend" in sql:
            return [{"ok": True}]
        if "pg_auth_members" in sql:
            return []
        if "usename = ANY(%s) AND NOT (datname = ANY(%s))" in sql:
            return []
        if "FROM pg_prepared_xacts" in sql:
            return [{"pending": self.prepared_pending}]
        if "pg_terminate_backend" in sql or "FROM pg_stat_activity" in sql:
            return []
        if sql.startswith("SELECT oid FROM pg_database"):
            name = params[0] if params else "project"
            self.current_db = name
            self.queried_databases.append(name)
            return [{"oid": self.oids.get(name, 16391)}]
        if "SELECT datname FROM pg_database WHERE datname = %s" in sql:
            return [{"datname": params[0] if params else "other"}]
        if "FROM pg_namespace" in sql:
            return [{"oid": 22001}]
        if "pg_get_functiondef" in sql:
            return [{"functiondef": "CREATE FUNCTION mst2_route_scope_valid(text) RETURNS boolean AS $$ SELECT n.core_schema_oid=22001 $$"}]
        if "to_regclass" in sql:
            if params and params[0] == "mst2_metadata_family_identity":
                return [{"family_regclass": "mst2_metadata_family_identity"}]
            return [{"namespace_regclass": "mst2_metadata_namespace"}]
        if sql in (br.SQL_CATALOG_BINDING_SQL, br.SQL_CATALOG_FAMILY_BINDING_SQL):
            return [{
                "database_oid": self.oids.get(self.current_db, 16391),
                "core_schema_oid": 22001,
                "metadata_schema_oid": 22001,
                "server_address": self.server_address,
                "server_port": self.server_port,
            }]
        if "cl_webhook_outbox" in sql:
            return [{"id": 1, "state": "sent", "lease_epoch": 0, "attempt_count": 0, "updated_at": "t0"}]
        return []

    def execute(self, sql, params=()):
        self.executed.append(sql)
        return 1

    def control_connect(self, maintenance_db):
        return True

    def connect(self, database):
        from tests.test_restore_fence_drain_and_rollback import _WritableClient
        return _WritableClient(database)

    def oracle_client(self, database):
        client = FullPg(self.oids)
        client.current_db = database
        client.server_address = self.server_address
        client.server_port = self.server_port
        client.queried_databases = self.queried_databases
        return client

    def connect_readonly(self, database):
        return _ReadonlyClient()


class RestoreRunner:
    def __init__(self, pg=None):
        self.calls = []
        self.events = []
        self.pg = pg

    def run(self, argv, *, stdin=None, input=None):
        argv = [str(part) for part in argv]
        self.calls.append(argv)
        if "--help" in argv:
            self.events.append("probe")
            return 0, REBIND_HELP, ""
        if "rebind-storage-identity" in argv:
            if "-i" not in argv or argv[argv.index("--database-url-fd") + 1] != "0":
                return 86, "", "stdin contract missing"
            address = argv[argv.index("--target-server-address") + 1]
            port = int(argv[argv.index("--target-server-port") + 1])
            if self.pg is not None:
                self.pg.server_address = address
                self.pg.server_port = port
            self.events.append("rebind:" + address)
            return 0, json.dumps({"rebound": True}), ""
        return 1, "", "unsupported"


def pkt(line):
    payload = line.encode("utf-8") + b"\n"
    return ("%04x" % (len(payload) + 4)).encode("ascii") + payload


class FullTransport:
    def __call__(self, method, url, headers, body):
        path = "/" + url.split("://", 1)[-1].split("/", 1)[1]
        if path in ("/api/v1/health", "/api/v1/status"):
            return {"status": 200, "body": b"{}"}
        if path == "/api/openapi.json":
            return {"status": 200, "body": json.dumps({"openapi": "3.0.1", "paths": {}}).encode("utf-8")}
        if path.startswith("/api/v1/repos"):
            return {"status": 200, "body": json.dumps({"items": []}).encode("utf-8")}
        if path.endswith("/project.git/info/refs?service=git-upload-pack"):
            body = pkt("version 2") + pkt("ls-refs") + pkt("fetch=shallow") + b"0000"
            return {"status": 200, "body": body}
        return {"status": 404, "body": b"{}"}


def full_plan():
    return {
        "mode": "megaui",
        "access": "local",
        "features": {"traces": False, "oci": True, "artifacts": True},
        "targets": {"core": "http://127.0.0.1:19000"},
        "auth": {"token": "fixture-token"},
        "project": "project",
        "scope_prefix": "dltest-",
    }


def raw_archive(path, members):
    records = []
    for member in members:
        data = member.get("data", b"")
        records.append({
            "name": member["name"],
            "size": len(data),
            "mode": member.get("mode", 0o600),
            "sha256": hashlib.sha256(data).hexdigest(),
            "classification": member.get("classification", "payload"),
        })
    document = {
        "schema": br.ARCHIVE_SCHEMA,
        "bundle_kind": br.BUNDLE_KIND_BACKUP,
        "created_at": "2026-12-17T00:00:00Z",
        "members": records,
        "extra": {},
    }
    body = json.dumps(document, sort_keys=True).encode("utf-8")
    with tarfile.open(path, "w:gz") as archive:
        header = tarfile.TarInfo("manifest.json")
        header.size = len(body)
        header.mode = 0o600
        header.mtime = 0
        archive.addfile(header, io.BytesIO(body))
        for member in members:
            data = member.get("data", b"")
            info = tarfile.TarInfo(member["name"])
            info.mode = member.get("mode", 0o600)
            info.mtime = 0
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    os.chmod(path, 0o600)
    return Path(path)


def full_archive(path, identity=None):
    identity = identity or IDENTITY_DOC
    members = [
        {
            "name": "provenance/" + br.AUTHORITY_ARTIFACT,
            "data": json.dumps({"schema": "mega2.authority.v1", "generation": 3}, sort_keys=True).encode("utf-8"),
            "mode": 0o400,
            "classification": br.PROVENANCE_ONLY,
        },
        {
            "name": br.PG_IDENTITY_ARCHIVE_MEMBER,
            "data": json.dumps(identity, sort_keys=True).encode("utf-8"),
            "mode": 0o600,
        },
        {"name": "runtime/var-lib-mega2/db/pgdata.bin", "data": b"pgdata", "mode": 0o400},
        {"name": "pg/project.export", "data": DUMP_TEXT.encode("utf-8"), "mode": 0o600},
    ]
    return raw_archive(path, members)


def rollback_evidence(root):
    paths = (br.restore_fence_state_path(root), br._run_progress_path(root),
             br._payload_progress_path(root), root / br.DATABASE_SWAP_NAME)
    return {path: path.read_bytes() for path in paths}


def restore_arguments(tmp, **overrides):
    root = Path(tmp)
    resume = bool(overrides.pop("resume", False))
    identity = overrides.pop("identity", IDENTITY_DOC)
    manifest = root / "deployment-manifest.json"
    if not resume:
        manifest = write_manifest(root, generation=3)
    mega2_root = root / "var-lib-mega2"
    mega2_root.mkdir(exist_ok=True)
    if not resume:
        (mega2_root / "db").mkdir(exist_ok=True)
        (mega2_root / "db" / "pgdata.bin").write_bytes(b"old-pgdata")
    archive_path = root / "restore.tar.gz"
    if resume and archive_path.is_file():
        archive = archive_path
    else:
        archive = full_archive(archive_path, identity=identity)
    fence = pin_fence("tx-full")
    docker = FullDocker()
    attach_authority(docker, root)
    pg = FullPg()
    runner = RestoreRunner(pg)
    starts = []
    real_docker_run = docker.run

    def observed_docker_run(argv, **kwargs):
        if argv and argv[0] == "start":
            runner.events.append("production-start")
        return real_docker_run(argv, **kwargs)

    docker.run = observed_docker_run

    def start_target():
        starts.append(len(starts) + 1)
        runner.events.append("target-start")

    database_url = tempfile.TemporaryFile()
    unittest.addModuleCleanup(database_url.close)
    database_url.write(b"postgresql://fixture.invalid/project")
    database_url.seek(0)
    arguments = dict(
        manifest_path=manifest,
        authority_root=tmp,
        archive_path=archive,
        tx_id="tx-full",
        docker=docker,
        pg=pg,
        fence_state=fence,
        managed_dbs=["project"],
        managed_roles=["mega2_app"],
        maintenance_db="postgres",
        unrelated_db="other",
        mega2_root=mega2_root,
        image_ids=dict(PIN_IMAGES),
        clone_images=dict(CLONE_DEPENDENCIES),
        manifest_document=manifest_doc(root, generation=3),
        identity_document=identity,
        source_identity=identity,
        target={
            "server_address": CLONE_ADDRESS,
            "server_port": CLONE_PORT,
            "database": "project",
            "database_url_fd": database_url.fileno(),
        },
        target_server_address=CLONE_ADDRESS,
        target_server_port=CLONE_PORT,
        production_server_address=PRODUCTION_ADDRESS,
        production_server_port=PRODUCTION_PORT,
        expected_oracle={
            "database_oid": 16391,
            "schema_oid": 22001,
            "embedded_oid": 22001,
            "server_address": CLONE_ADDRESS,
            "server_port": CLONE_PORT,
            "family_required": True,
        },
        runner=runner,
        plan=full_plan(),
        transport=FullTransport(),
        clone_work_root=str(root / "clone"),
        existing_data=False,
        confirm_destroy=True,
        ready_interval=0,
        start_target=start_target,
    )
    arguments.update(overrides)
    arguments.setdefault("pg_factory", arguments["pg"].oracle_client)
    if "pg" in overrides and "runner" not in overrides:
        arguments["runner"] = RestoreRunner(arguments["pg"])
    if "docker" in overrides:
        docker = arguments["docker"]
        attach_authority(docker, root)
        real_docker_run = docker.run

        def observed_override(argv, **kwargs):
            if argv and argv[0] == "start":
                arguments["runner"].events.append("production-start")
            return real_docker_run(argv, **kwargs)

        docker.run = observed_override
    return arguments, arguments["docker"], arguments["pg"], arguments["runner"]


def run_full_restore(tmp, **overrides):
    arguments, docker, pg, runner = restore_arguments(tmp, **overrides)
    return br.run_restore(**arguments), docker, pg, runner


class FenceCleanupAndUnlockTests(unittest.TestCase):
    def test_dl136_cleanup_is_idempotent_and_never_deletes_a_newer_fence(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = FullDocker()
            fence = pin_fence("tx-residue")
            br.tag_restore_containers(docker, fence, "tx-residue")
            br.write_restore_rollback_compose(tmp, fence, "tx-residue")
            recovery = Path(tmp) / "rollback-recovery-tx-residue.yml"
            recovery.write_text("services: {}\n", encoding="utf-8")
            br.open_restore_fence_state(tmp, fence)
            removed = br.cleanup_fence_residue(docker, tmp, fence, "tx-residue")
            self.assertTrue(removed["fence_state"])
            self.assertEqual(len(removed["rollback_tags"]), 2)
            self.assertEqual(
                br.count_fence_residue(docker, tmp, "tx-residue", fence["rollback_tags"].values()),
                {"fence_state": 0, "rollback_compose": 0, "rollback_recovery": 0, "rollback_tag": 0},
            )

        with tempfile.TemporaryDirectory() as tmp:
            docker = FullDocker()
            fence_a = pin_fence("tx-A")
            br.tag_restore_containers(docker, fence_a, "tx-A")
            br.open_restore_fence_state(tmp, fence_a)
            fence_b = pin_fence("tx-B")
            br.write_private_file(br.restore_fence_state_path(tmp), json.dumps(fence_b), mode=0o600)
            with self.assertRaises(br.BackupError) as mismatch:
                br.cleanup_fence_residue(docker, tmp, fence_a, "tx-A")
            self.assertEqual(mismatch.exception.code, "RESTORE_FENCE_TX_MISMATCH")
            self.assertEqual(json.loads(br.restore_fence_state_path(tmp).read_text(encoding="utf-8"))["tx_id"], "tx-B")

        with tempfile.TemporaryDirectory() as tmp:
            docker = FullDocker()
            fence = pin_fence("tx-missing-tag")
            br.tag_restore_containers(docker, fence, "tx-missing-tag")
            br.open_restore_fence_state(tmp, fence)
            docker.fail_second_rm_once = True
            with self.assertRaises(br.BackupError):
                br.cleanup_fence_residue(docker, tmp, fence, "tx-missing-tag")
            removed = br.cleanup_fence_residue(docker, tmp, fence, "tx-missing-tag")
            self.assertTrue(removed["fence_state"])
            self.assertFalse(br.restore_fence_state_path(tmp).exists())

    def test_dl136_public_and_internal_restore_missing_archive(self):
        self.assertTrue(br.restore_cli_open())
        self.assertIsNone(br.gate_refusal_code("restore"))
        err = io.StringIO()
        out = io.StringIO()
        code = br.restore_cli(
            ["--non-interactive", "restore", "--confirm-destroy", "/nonexistent.tar.gz"], out=out, err=err
        )
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "RESTORE_ARCHIVE_MISSING")
        self.assertEqual(out.getvalue(), "")
        deploy = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        proc = subprocess.run(
            [str(deploy), "--non-interactive", "restore", "--confirm-destroy", "/nonexistent.tar.gz"],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(json.loads(proc.stderr)["error"]["code"], "RESTORE_ARCHIVE_MISSING")

    def test_dl136_restore_entry_binds_the_confirmed_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive_a = full_archive(Path(tmp) / "a.tar.gz")
            archive_b = full_archive(Path(tmp) / "b.tar.gz")
            err = io.StringIO()
            code = br.restore_cli(
                ["restore", "--confirm-destroy", str(archive_a)],
                out=io.StringIO(), err=err,
                drivers={"archive_path": archive_b, "confirm_destroy": True},
            )
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "RESTORE_ARCHIVE_CONFLICT")
            with mock.patch.object(br, "run_restore", return_value={"ok": True}) as run:
                code = br.restore_cli(
                    ["restore", "--confirm-destroy", str(archive_a)],
                    out=io.StringIO(), err=io.StringIO(), drivers={"confirm_destroy": True},
                )
            self.assertEqual(code, 0)
            self.assertEqual(run.call_args.kwargs["archive_path"], str(archive_a))
            self.assertTrue(run.call_args.kwargs["confirm_destroy"])

    def test_dl136_bound_archive_and_missing_production_fail_before_drain(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(br.BackupError) as mismatch:
                run_full_restore(tmp, identity_document=IDENTITY_WITHOUT_BINDING)
            self.assertEqual(mismatch.exception.code, "PG_IDENTITY_METADATA_MISMATCH")
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(br.BackupError) as missing:
                run_full_restore(tmp, production_server_address=None, production_server_port=None)
            self.assertEqual(missing.exception.code, br.PRODUCTION_REBIND_MISSING)
            root = Path(tmp)
            self.assertFalse((root / "restore-fence-state.json").exists())
            self.assertFalse((root / "rollback-compose-tx-full.yml").exists())

    def test_dl136_full_restore_promotes_payload_restores_acl_and_starts_production(self):
        with tempfile.TemporaryDirectory() as tmp:
            result, docker, pg, runner = run_full_restore(tmp)
            root = Path(tmp)
            self.assertTrue(result["ok"])
            self.assertEqual(result["final_rebind_missing"], 0)
            self.assertEqual((root / "var-lib-mega2" / "db" / "pgdata.bin").read_bytes(), b"pgdata")
            self.assertEqual(sorted(result["production_started"]), ["mega2-mega2-1", "mega2-rustfs"])
            self.assertTrue(any(sql.startswith("GRANT CONNECT") for sql in pg.executed))
            self.assertEqual(result["production_rebind"]["target_server_address"], PRODUCTION_ADDRESS)
            self.assertEqual(result["rebind"]["target_server_address"], CLONE_ADDRESS)
            rebind_events = [index for index, event in enumerate(runner.events) if event.startswith("rebind:")]
            # The target, the clone's own copy, then the official address.
            self.assertEqual([runner.events[index] for index in rebind_events], [
                "rebind:" + address for address in (CLONE_ADDRESS, CloneServer.ADDRESS, PRODUCTION_ADDRESS)
            ])
            production_events = [index for index, event in enumerate(runner.events) if event == "production-start"]
            self.assertEqual(len(production_events), 2)
            self.assertGreater(min(production_events), max(rebind_events))
            self.assertTrue(all(call[call.index("--database-url-fd") + 1] == "0" for call in runner.calls if "--database-url-fd" in call))
            self.assertEqual(result["commit"]["generation"], 4)
            self.assertFalse((root / "restore-fence-state.json").exists())
            self.assertFalse((root / "rollback-compose-tx-full.yml").exists())
            self.assertFalse((root / ".restore-previous-var-lib-mega2-tx-full").exists())
            self.assertIn("pull_policy: never", (root / "pinned-images-override.yml").read_text(encoding="utf-8"))
            self.assertEqual(docker.containers["mega2-mega2-1"]["HostConfig"]["RestartPolicy"]["Name"], "unless-stopped")
            self.assertEqual(docker.containers["mega2-rustfs"]["HostConfig"]["RestartPolicy"]["Name"], "unless-stopped")
            resumed, docker, pg, runner = run_full_restore(tmp, resume=True, docker=docker, pg=pg, runner=runner)
            self.assertTrue(resumed["ok"])
            self.assertTrue(resumed["resumed_cleanup"])
            self.assertEqual(resumed["commit"]["generation"], 4)
            self.assertFalse((root / "promotable").exists())

    def test_dl136_initially_revoked_connect_is_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock = json.loads(json.dumps(PIN_LOCK))
            lock["preimage"]["project"]["public_connect"] = False
            fence = br.restore_fence_document(
                "tx-full",
                [
                    container_doc("mega2-mega2-1", PIN_IMAGES["mega2"], service="mega2"),
                    container_doc("mega2-rustfs", PIN_IMAGES["rustfs"], service="rustfs"),
                ],
                lock,
                expected_services=["mega2-mega2-1", "mega2-rustfs"],
            )
            result, docker, pg, runner = run_full_restore(tmp, fence_state=fence)
            self.assertTrue(result["ok"])
            self.assertFalse(any(sql.startswith("GRANT CONNECT") for sql in pg.executed))
            self.assertTrue(any(sql.startswith("REVOKE CONNECT") for sql in pg.executed))

    def test_dl136_post_drain_clone_failure_recovers_old_generation(self):
        class BrokenTransport(FullTransport):
            def __call__(self, method, url, headers, body):
                return {"status": 500, "body": b"failure"}

        with tempfile.TemporaryDirectory() as tmp:
            docker = FullDocker()
            pg = FullPg()
            runner = RestoreRunner(pg)
            with self.assertRaises(br.BackupError):
                run_full_restore(tmp, docker=docker, pg=pg, runner=runner, transport=BrokenTransport())
            root = Path(tmp)
            self.assertTrue((root / "restore-fence-state.json").exists())
            self.assertTrue((root / "rollback-compose-tx-full.yml").exists())
            self.assertTrue(any(sql.startswith("GRANT CONNECT") for sql in pg.executed))
            self.assertTrue(docker.containers["mega2-mega2-1"]["State"]["Running"])
            self.assertTrue(docker.containers["mega2-rustfs"]["State"]["Running"])
            self.assertEqual(pg.server_address, PRODUCTION_ADDRESS)
            self.assertEqual(pg.server_port, PRODUCTION_PORT)
            self.assertEqual((root / "var-lib-mega2" / "db" / "pgdata.bin").read_bytes(), b"old-pgdata")

    def test_dl136_open_entry_still_needs_drivers(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = full_archive(Path(tmp) / "restore.tar.gz")
            err = io.StringIO()
            code = br.restore_cli(["--confirm-destroy", str(archive)], out=io.StringIO(), err=err)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "RESTORE_DRIVERS_REQUIRED")

    def test_dl136_confirm_destroy_file_e2e_with_injected_drivers(self):
        with tempfile.TemporaryDirectory() as tmp:
            arguments, docker, pg, runner = restore_arguments(tmp)
            archive = arguments["archive_path"]
            drivers = dict(arguments)
            drivers.pop("archive_path")
            drivers.pop("confirm_destroy")
            out = io.StringIO()
            err = io.StringIO()
            code = br.restore_cli(
                ["restore", "--confirm-destroy", str(archive)],
                out=out, err=err, drivers=drivers,
            )
            self.assertEqual(code, 0, err.getvalue())
            payload = json.loads(out.getvalue())
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["commit"]["generation"], 4)
            self.assertEqual((Path(tmp) / "var-lib-mega2" / "db" / "pgdata.bin").read_bytes(), b"pgdata")

    def test_dl136_drain_failure_recovers_connect_and_running_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            pg = FullPg()
            pg.prepared_pending = 1
            docker = FullDocker()
            with self.assertRaises(br.BackupError) as caught:
                run_full_restore(tmp, docker=docker, pg=pg)
            self.assertEqual(caught.exception.code, "EXTERNAL_PG_PREPARED_XACTS_PRESENT")
            self.assertTrue(any(sql.startswith("GRANT CONNECT") for sql in pg.executed))
            self.assertTrue(docker.containers["mega2-mega2-1"]["State"]["Running"])
            self.assertTrue(docker.containers["mega2-rustfs"]["State"]["Running"])
            self.assertEqual(
                docker.containers["mega2-mega2-1"]["HostConfig"]["RestartPolicy"]["Name"],
                "unless-stopped",
            )

    def interrupt_after_promotion(self, arguments):
        real_promote = br._promote_verified_payload

        def promote_then_die(*args, **kwargs):
            real_promote(*args, **kwargs)
            raise br.BackupError("RESTORE_FAILED", "simulated hard kill after promotion")

        with mock.patch.object(br, "_promote_verified_payload", promote_then_die), \
                mock.patch.object(br, "_restore_payload_backup", return_value=False), \
                mock.patch.object(br, "cutover_failure_recovery", return_value={}), \
                mock.patch.object(br, "_restore_must_roll_forward", return_value=False):
            with self.assertRaises(br.BackupError) as caught:
                br.run_restore(**arguments)
        self.assertEqual(caught.exception.code, "RESTORE_PAYLOAD_ROLLBACK_FAILED")
        self.assertEqual(caught.exception.__cause__.code, "RESTORE_FAILED")

    def test_dl136_retry_requires_bound_payload_before_revert(self):
        for had_live in (True, False):
            with self.subTest(had_live=had_live), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                a, b = root / "mega2_a", root / "mega2_b"
                arguments, _, _, _ = restore_arguments(tmp, mega2_root=a)
                if had_live:
                    (root / "var-lib-mega2").rename(a)
                self.interrupt_after_promotion(arguments)
                b.mkdir()
                (a / "sentinel").write_bytes(b"promoted A")
                (b / "sentinel").write_bytes(b"unrelated B")
                tx_id = arguments["tx_id"]
                backup = br._payload_backup_path(root, tx_id)
                (root / br.DATABASE_SWAP_NAME).write_text(json.dumps({"tx_id": tx_id}))
                path = br._payload_progress_path(root)
                payload = json.loads(path.read_bytes())
                self.assertIs(payload["had_live_payload"], had_live)
                self.assertEqual(payload["target"], str(a.resolve()))
                self.assertEqual(payload["backup"], str(backup.resolve()))
                fence = br.restore_fence_state_path(root)
                run = br._run_progress_path(root)
                for record in (fence, run):
                    doc = json.loads(record.read_bytes())
                    self.assertEqual(doc["mega2_root"], payload["target"])
                    self.assertEqual(doc["payload_backup"], payload["backup"])

                def refuse(destination, absent=None):
                    def snapshot():
                        if absent is None:
                            return rollback_evidence(root)
                        self.assertFalse(os.path.lexists(absent))
                        return {item: item.read_bytes() for item in
                                (fence, run, path, root / br.DATABASE_SWAP_NAME) if item != absent}

                    before = snapshot()
                    loader = mock.Mock()
                    with mock.patch.object(br, "restore_admission") as admission:
                        with self.assertRaises(br.BackupError) as caught:
                            br.run_restore(**dict(arguments, mega2_root=destination, database_loader=loader))
                    self.assertEqual(caught.exception.code, "RESTORE_PAYLOAD_ROLLBACK_FAILED")
                    loader.revert.assert_not_called()
                    admission.assert_not_called()
                    self.assertEqual(snapshot(), before)
                    self.assertEqual((a / "sentinel").read_bytes(), b"promoted A")
                    self.assertEqual((b / "sentinel").read_bytes(), b"unrelated B")
                    self.assertEqual(backup.exists(), had_live)

                refuse(b)
                for missing in ((fence, path) if had_live else (fence,)):
                    original = missing.read_bytes()
                    missing.unlink()
                    refuse(b if missing == fence else a, absent=missing)
                    missing.write_bytes(original)
                for record, key in ((fence, "mega2_root"), (run, "payload_backup"),
                                    (path, "target"), (path, "backup"), (path, "tx_id")):
                    with self.subTest(record=record.name, key=key):
                        original = record.read_bytes()
                        record.write_text(json.dumps({**json.loads(original), key: str(b)}))
                        refuse(a)
                        record.write_bytes(original)
                for key in ("target", "backup"):
                    path.write_text(json.dumps({k: v for k, v in payload.items() if k != key}))
                    refuse(a)
                path.write_bytes(b"{")
                refuse(a)

    def test_dl136_promotion_journal_retry_restores_old_payload_then_succeeds(self):
        with tempfile.TemporaryDirectory() as tmp:
            arguments, _, _, _ = restore_arguments(tmp)
            self.interrupt_after_promotion(arguments)
            root = Path(tmp)
            self.assertTrue((root / ".restore-previous-var-lib-mega2-tx-full").exists())
            self.assertEqual((root / "var-lib-mega2" / "db" / "pgdata.bin").read_bytes(), b"pgdata")
            stored = br.read_restore_fence_state(root)
            self.assertEqual(stored["project"], "mega2")
            self.assertEqual(stored["authority_root"], str(root))
            payload = json.loads(br._payload_progress_path(root).read_bytes())
            self.assertEqual(payload["phase"], "promoted")
            self.assertIs(payload["had_live_payload"], True)
            self.assertEqual(payload["source_generation"], br._disk_generation(arguments["manifest_path"]))
            backup = br._payload_backup_path(root, arguments["tx_id"])
            unavailable = backup.rename(root / "unavailable")
            swap = root / br.DATABASE_SWAP_NAME
            swap.write_text(json.dumps({"tx_id": arguments["tx_id"]}))
            evidence = rollback_evidence(root)
            loader = mock.Mock()
            with mock.patch.object(br, "restore_admission") as admission:
                with self.assertRaises(br.BackupError) as retry:
                    br.run_restore(**arguments, database_loader=loader)
            self.assertEqual(retry.exception.code, "RESTORE_PAYLOAD_ROLLBACK_FAILED")
            loader.revert.assert_not_called()
            admission.assert_not_called()
            self.assertEqual(rollback_evidence(root), evidence)
            self.assertEqual((root / "var-lib-mega2/db/pgdata.bin").read_bytes(), b"pgdata")
            swap.unlink()
            unavailable.rename(backup)
            with self.assertRaises(br.BackupError) as mismatch:
                br.run_restore(**dict(arguments, tx_id="tx-other"))
            self.assertEqual(mismatch.exception.code, "RESTORE_FENCE_TX_MISMATCH")
            self.assertTrue((root / ".restore-previous-var-lib-mega2-tx-full").exists())
            result = br.run_restore(**arguments)
            self.assertTrue(result["ok"])
            self.assertEqual((root / "var-lib-mega2" / "db" / "pgdata.bin").read_bytes(), b"pgdata")
            self.assertEqual(result["commit"]["generation"], 4)

    def test_dl136_promotion_sync_failure_without_live_payload_rolls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            real_promote = br._promote_verified_payload

            def promote_then_fail_sync(*args, **kwargs):
                real_promote(*args, **kwargs)
                raise br.BackupError("RESTORE_FAILED", "simulated parent sync failure after promotion")

            arguments, docker, pg, runner = restore_arguments(tmp)
            live = Path(tmp) / "var-lib-mega2"
            if live.exists():
                shutil.rmtree(live)
            with mock.patch.object(br, "_promote_verified_payload", promote_then_fail_sync):
                with self.assertRaises(br.BackupError) as caught:
                    br.run_restore(**arguments)
            self.assertEqual(caught.exception.code, "RESTORE_FAILED")
            self.assertFalse((live / "db" / "pgdata.bin").exists())
            self.assertTrue(docker.containers["mega2-mega2-1"]["State"]["Running"])
            self.assertTrue(docker.containers["mega2-rustfs"]["State"]["Running"])
            self.assertEqual(pg.server_address, PRODUCTION_ADDRESS)
            self.assertEqual(pg.server_port, PRODUCTION_PORT)

    def test_dl136_generation_plus_one_rolls_forward_without_old_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            real_commit = br.commit_restore_cutover

            def commit_then_fail(*args, **kwargs):
                real_commit(*args, **kwargs)
                raise br.BackupError("RESTORE_FAILED", "simulated failure after generation+1")

            with mock.patch.object(br, "commit_restore_cutover", commit_then_fail):
                with self.assertRaises(br.BackupError):
                    run_full_restore(tmp)
            root = Path(tmp)
            document = json.loads((root / "deployment-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(int(document["generation"]), 4)
            self.assertEqual((root / "var-lib-mega2" / "db" / "pgdata.bin").read_bytes(), b"pgdata")
            self.assertNotEqual((root / "var-lib-mega2" / "db" / "pgdata.bin").read_bytes(), b"old-pgdata")

    def test_dl47_clone_prerequisites_are_proven_before_the_first_tag(self):
        gone = dict(CLONE_DEPENDENCIES, postgres="sha256:" + "9" * 64)
        for overrides, code in (({"clone_images": gone}, "CLONE_DEPENDENCY_MISSING"),
                                ({"outbox_database": "absent"}, "RESTORE_DUMP_MISSING")):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as tmp:
                arguments, docker, pg, _runner = restore_arguments(tmp, **overrides)
                with self.assertRaises(br.BackupError) as caught:
                    br.run_restore(**arguments)
                self.assertEqual(caught.exception.code, code)
                self.assertEqual((docker.tags, pg.executed), ({}, []))
                self.assertFalse(br.restore_fence_state_path(tmp).exists())

    def interrupted(self, tmp, name):
        """A restore killed inside `name`, once generation+1 is durable."""
        arguments, docker, pg, runner = restore_arguments(tmp)
        with mock.patch.object(br, name, side_effect=KeyboardInterrupt("killed")):
            with self.assertRaises(KeyboardInterrupt):
                br.run_restore(**arguments)
        document = json.loads((Path(tmp) / "deployment-manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(document["generation"], 4)
        docker.calls.clear()
        return arguments, docker, pg

    def test_dl136_resume_verifies_its_evidence_before_production_starts(self):
        def moved(arguments, _pg):
            arguments["production_server_address"] = "198.51.100.77"

        def another_port(arguments, _pg):
            arguments["production_server_port"] = PRODUCTION_PORT + 1

        def rebound_elsewhere(_arguments, pg):
            pg.server_address = "198.51.100.77"

        def replaced(_arguments, pg):
            pg.oids["project"] = 99999

        for change, code in ((moved, "RESTORE_EVIDENCE_MISMATCH"), (another_port, "RESTORE_EVIDENCE_MISMATCH"),
                             (rebound_elsewhere, None), (replaced, None)):
            with self.subTest(change=change.__name__), tempfile.TemporaryDirectory() as tmp:
                arguments, docker, pg = self.interrupted(tmp, "_finish_committed_restore")
                changed = dict(arguments)
                change(changed, pg)
                with self.assertRaises(br.BackupError) as caught:
                    br.run_restore(**changed)
                if code:
                    self.assertEqual(caught.exception.code, code)
                self.assertEqual([call for call in docker.calls if call[0] in ("start", "compose", "update")], [])
                self.assertTrue(br.restore_fence_state_path(tmp).exists())
        with tempfile.TemporaryDirectory() as tmp:
            arguments, docker, _pg = self.interrupted(tmp, "_finish_committed_restore")
            result = br.run_restore(**arguments)
            self.assertTrue(result["ok"])
            self.assertEqual(len([call for call in docker.calls if call[0] == "start"]), 2)

    def test_dl136_two_database_oracle_is_checked_before_startup(self):
        with tempfile.TemporaryDirectory() as tmp:
            pg = FullPg(oids={"project": 16391, "analytics": 16392})
            expected = {
                "project": {
                    "database_oid": 16391,
                    "schema_oid": 22001,
                    "embedded_oid": 22001,
                    "server_address": CLONE_ADDRESS,
                    "server_port": CLONE_PORT,
                    "family_required": True,
                },
                "analytics": {
                    "database_oid": 16392,
                    "schema_oid": 22001,
                    "embedded_oid": 22001,
                    "server_address": CLONE_ADDRESS,
                    "server_port": CLONE_PORT,
                    "family_required": True,
                },
            }
            result, docker, pg, runner = run_full_restore(
                tmp,
                identity=IDENTITY_TWO_DB,
                identity_document=IDENTITY_TWO_DB,
                source_identity=IDENTITY_TWO_DB,
                expected_oracle=expected,
                pg=pg,
                managed_dbs=["project", "analytics"],
                fence_state=br.restore_fence_document(
                    "tx-full",
                    [
                        container_doc("mega2-mega2-1", PIN_IMAGES["mega2"], service="mega2"),
                        container_doc("mega2-rustfs", PIN_IMAGES["rustfs"], service="rustfs"),
                    ],
                    {
                        "maintenance_db": "postgres",
                        "apply_order": ["project", "analytics"],
                        "preimage": {
                            "project": {"public_connect": True, "role_connect": {"mega2_app": False}},
                            "analytics": {"public_connect": True, "role_connect": {"mega2_app": False}},
                        },
                    },
                    expected_services=["mega2-mega2-1", "mega2-rustfs"],
                ),
            )
            self.assertTrue(result["ok"])
            self.assertIn("project", pg.queried_databases)
            self.assertIn("analytics", pg.queried_databases)

    def test_dl136_production_recreates_restored_images_and_restart_policy(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = FullDocker(images=OLD_IMAGES)
            docker.pinned_images = dict(RESTORED_IMAGES)
            fence = br.restore_fence_document(
                "tx-full",
                [
                    container_doc("mega2-mega2-1", OLD_IMAGES["mega2"], service="mega2"),
                    container_doc("mega2-rustfs", OLD_IMAGES["rustfs"], service="rustfs"),
                ],
                PIN_LOCK,
                expected_services=["mega2-mega2-1", "mega2-rustfs"],
            )
            result, docker, pg, runner = run_full_restore(
                tmp, docker=docker, fence_state=fence, image_ids=dict(RESTORED_IMAGES),
            )
            self.assertTrue(result["ok"])
            self.assertEqual(docker.containers["mega2-mega2-1"]["Image"], RESTORED_IMAGES["mega2"])
            self.assertEqual(docker.containers["mega2-rustfs"]["Image"], RESTORED_IMAGES["rustfs"])
            self.assertEqual(docker.containers["mega2-mega2-1"]["HostConfig"]["RestartPolicy"]["Name"], "unless-stopped")
            self.assertTrue(any("--force-recreate" in call for call in docker.calls if call and call[0] == "compose"))

    def test_dl136_admitted_archive_swap_is_refused_before_staging(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive_a = full_archive(Path(tmp) / "a.tar.gz")
            archive_b = full_archive(Path(tmp) / "b.tar.gz", identity=IDENTITY_WITHOUT_BINDING)
            admitted = br.archive_preflight(archive_a)
            with self.assertRaises(br.BackupError) as caught:
                br.extract_promotable(archive_b, tmp, admitted=admitted)
            self.assertEqual(caught.exception.code, "ARCHIVE_IDENTITY_CHANGED")


class SwapPg(FullPg):
    """`FullPg` plus a database catalogue that rename, create and drop really change."""

    def __init__(self, databases=None, bound=False):
        super().__init__()
        self.databases = dict(databases or {"project": 16391})
        self.contents = {name: "old" for name in self.databases}
        self.bound = bound
        self.next_oid = 50000
        self.owned = True

    def read(self, database, sql, params=()):
        return self.query(sql, params)

    def query(self, sql, params=()):
        if sql == br.SERVER_VERSION_SQL:
            return [{"version": 160004}]
        if sql == br.DATABASE_SHAPE_SQL:
            name = params[0]
            if name not in self.databases:
                return []
            return [{
                "datname": name, "oid": self.databases[name], "owner": "own er", "encoding": "UTF8",
                "tablespace": "pg_default", "owned": self.owned, "createdb": True,
                "record": {"datcollate": "C", "datctype": "C", "datlocprovider": "c", "datconnlimit": -1},
            }]
        if sql == br.PG_RELATION_SCHEMA_SQL:
            return [{"schema_name": "public"}] if self.bound else []
        if "SELECT metadata_schema FROM" in sql:
            return [{"metadata_schema": "meta_q"}]
        if sql == br.LOCK_ACL_SQL:
            return [{"datname": params[0], "datacl": None, "owner": "own er"}]
        if sql in (br.DATABASE_PRIVILEGES_SQL, br.DATABASE_SETTINGS_SQL):
            return []
        return super().query(sql, params)

    def execute(self, sql, params=()):
        rename = re.fullmatch(r'ALTER DATABASE "(.+)" RENAME TO "(.+)"', sql)
        create = re.match(r'CREATE DATABASE "([^"]+)"', sql)
        drop = re.match(r'DROP DATABASE (IF EXISTS )?"([^"]+)"', sql)
        if rename:
            for table in (self.databases, self.contents):
                table[rename.group(2)] = table.pop(rename.group(1))
        elif create:
            self.next_oid += 1
            self.databases[create.group(1)] = self.next_oid
            self.contents[create.group(1)] = ""
        elif drop:
            self.databases.pop(drop.group(2), None)
            self.contents.pop(drop.group(2), None)
        return super().execute(sql, params)


class ShippedDriverHost:
    """The programs the shipped drivers start: `docker` and `psql`."""

    def __init__(self, root, bound=False):
        self.docker = FullDocker()
        self.docker.references = {
            "postgres:16": CLONE_DEPENDENCIES["postgres"], br.CLONE_REDIS_IMAGE: CLONE_DEPENDENCIES["redis"],
        }
        attach_authority(self.docker, root)
        self.pg = SwapPg(bound=bound)
        self.runner = RestoreRunner()
        self.programs = []
        self.load_rc = 0
        host = self

        class HostedPg(br.LivePg):
            """The shipped client; only the server behind it is replaced."""

            def query(self, sql, params=()):
                self._query_script(sql, params, "marker")
                return host.pg.query(sql, params)

            def execute(self, sql, params=()):
                br.bind_pg_params(sql, params)
                return host.pg.execute(sql, params)

            def _clone(self, database, **overrides):
                return HostedPg(host=self.host, port=self.port, user=self.user, database=database)

            def connect(self, database):
                return host.pg.connect(database)

            def connect_readonly(self, database):
                return host.pg.connect_readonly(database)

            def control_connect(self, maintenance_db):
                return True

        self.client = HostedPg

    def spawn(self, argv, *, input=None, stdin=None, capture_output=True, text=True, timeout=None, env=None):
        self.programs.append([str(item) for item in argv])
        if argv[0] == "docker":
            if "rebind-storage-identity" in argv:
                rc, out, err = self.runner.run(argv[1:])
            elif argv[1] == "ps" and "--format" in argv and "{{.Names}}" in argv:
                rc, out, err = 0, "".join(name + "\n" for name in self.docker.containers), ""
            else:
                stream = io.BytesIO(input) if isinstance(input, bytes) else (input or stdin)
                rc, out, err = self.docker.run(argv[1:], **({} if stream is None else {"input": stream}))
        elif argv[0] == "psql":
            database = argv[argv.index("-d") + 1]
            if self.load_rc == 0:
                self.pg.contents[database] = Path(argv[argv.index("-f") + 1]).read_text(encoding="utf-8")
            rc, out, err = self.load_rc, "", "ERROR: load failed" if self.load_rc else ""
        else:
            raise AssertionError("unexpected program %s" % argv[0])
        if not text:
            out, err = out.encode("utf-8"), err.encode("utf-8")
        return subprocess.CompletedProcess(argv, rc, out, err)


class ShippedRestoreDriverTests(unittest.TestCase):
    """`restore` with no injected drivers must work, or refuse before the drain."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        os.chmod(self.root, 0o700)
        write_manifest(self.root, generation=3)
        (self.root / "var-lib-mega2" / "db").mkdir(parents=True)
        (self.root / "var-lib-mega2" / "db" / "data.bin").write_bytes(b"old")
        self.env = {
            "MEGA2_AUTHORITY_ROOT": str(self.root), "MEGA2_PG_HOST": "db.invalid", "MEGA2_PG_PORT": "5432",
            "MEGA2_PG_USER": "control", "MEGA2_RESTORE_UNRELATED_DB": "other", "MEGA2_RESTORE_ROLES": "mega2_app",
        }

    def archive(self, identity, dump=DUMP_TEXT):
        path = self.root / "restore.tar.gz"
        members = [
            {"name": "runtime/var-lib-mega2/db/data.bin", "data": b"new", "mode": 0o600},
            {"name": br.PG_IDENTITY_FILE, "data": json.dumps(identity), "mode": 0o600},
        ]
        if dump is not None:
            members.append({"name": "pg/project.export", "data": dump, "mode": 0o600})
        br.write_archive(path, members)
        return path

    def restore(self, host, archive, **env):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {**self.env, **env}), \
                mock.patch.object(br, "LivePg", host.client), \
                mock.patch.object(br.subprocess, "run", host.spawn), \
                mock.patch.object(br.shutil, "which", lambda name: "/usr/bin/" + name), \
                mock.patch.object(br, "CLONE_READY_INTERVAL", 0):
            code = br.restore_cli(["--non-interactive", "restore", "--confirm-destroy", str(archive)], out=out, err=err)
        return code, json.loads(out.getvalue() if code == 0 else err.getvalue())

    def assert_untouched(self, host):
        self.assertEqual([call for call in host.docker.calls if call[0] in ("tag", "update", "stop", "start", "compose")], [])
        self.assertEqual(host.pg.executed, [])
        self.assertEqual(host.docker.tags, {})
        self.assertFalse(br.restore_fence_state_path(self.root).exists())
        self.assertEqual((self.root / "var-lib-mega2" / "db" / "data.bin").read_bytes(), b"old")

    def test_dl136_unbound_restore_commits_through_the_shipped_drivers(self):
        host = ShippedDriverHost(self.root)
        code, result = self.restore(host, self.archive(IDENTITY_WITHOUT_BINDING))
        self.assertEqual(code, 0, result)
        self.assertEqual((self.root / "var-lib-mega2" / "db" / "data.bin").read_bytes(), b"new")
        self.assertEqual(json.loads((self.root / "deployment-manifest.json").read_text())["generation"], 4)
        self.assertEqual(host.pg.contents, {"project": DUMP_TEXT})
        self.assertEqual(host.docker.clone.loaded, {"project": DUMP_TEXT.encode("utf-8")})
        self.assertEqual(host.docker.clone.contents, {})
        self.assertNotEqual(host.pg.databases["project"], 16391)
        self.assertIn('REVOKE CONNECT ON DATABASE project FROM PUBLIC, mega2_app', host.pg.executed)
        self.assertTrue(all(doc["State"]["Running"] for doc in host.docker.containers.values()))
        self.assertFalse((self.root / br.DATABASE_SWAP_NAME).exists())
        self.assertFalse(br.restore_fence_state_path(self.root).exists())
        self.assertEqual(sorted(host.docker.tags), [br.active_current_tag("mega2", name) for name in ("mega2", "rustfs")])

    def test_dl136_shipped_retry_refuses_changed_or_omitted_payload_root(self):
        host = ShippedDriverHost(self.root)
        archive = self.archive(IDENTITY_WITHOUT_BINDING)
        default = self.root / "var-lib-mega2"
        a = default.rename(self.root / "mega2_a")
        key = "MEGA2_RESTORE_MEGA2_ROOT"
        with mock.patch.object(br, "commit_restore_cutover", side_effect=OSError("before commit")), \
                mock.patch.object(br, "_restore_payload_backup", return_value=False):
            code, result = self.restore(host, archive, **{key: str(a)})
        self.assertEqual((code, result["error"]["code"]), (2, "RESTORE_PAYLOAD_ROLLBACK_FAILED"))
        self.assertEqual((a / "db/data.bin").read_bytes(), b"new")
        (a / "sentinel").write_bytes(b"promoted A")
        forbidden = (
            "restore_external_pg_lock_state", "cutover_failure_recovery", "rollback_restore_runtime",
            "rebuild_restore_containers", "_restore_recorded_runtime", "_restore_payload_backup",
        )
        for b in (self.root / "mega2_b", default):
            with self.subTest(destination=b.name), mock.patch.dict(os.environ):
                os.environ.pop(key, None)
                overrides = {} if b == default else {key: str(b)}
                b.mkdir()
                (b / "sentinel").write_bytes(b"unrelated B")
                evidence = rollback_evidence(self.root)
                sql_start = len(host.pg.executed)
                docker_start = len(host.docker.calls)
                with mock.patch.multiple(br, **{name: mock.DEFAULT for name in forbidden}) as recovery:
                    code, result = self.restore(host, archive, **overrides)
                self.assertEqual(code, 2, result)
                self.assertEqual(result["error"]["code"], "RESTORE_PAYLOAD_ROLLBACK_FAILED")
                for operation in recovery.values():
                    operation.assert_not_called()
                for sql in host.pg.executed[sql_start:]:
                    self.assertNotRegex(sql, r"(?i)\b(?:DROP DATABASE|ALTER DATABASE .* RENAME|GRANT CONNECT)\b")
                self.assertFalse(any(call[0] == "start" for call in host.docker.calls[docker_start:]))
                self.assertEqual((a / "sentinel").read_bytes(), b"promoted A")
                self.assertEqual((b / "sentinel").read_bytes(), b"unrelated B")
                self.assertEqual(rollback_evidence(self.root), evidence)

    def test_dl136_failed_payload_rename_keeps_access_closed_and_recovery_files(self):
        host = ShippedDriverHost(self.root)
        archive = self.archive(IDENTITY_WITHOUT_BINDING)
        live = self.root / "var-lib-mega2"
        replace = os.replace
        failed = []

        def fail_backup_rename(src, dst, **kwargs):
            if Path(dst) == live and Path(src).name.startswith(".restore-previous-var-lib-mega2-"):
                failed.append(Path(src))
                raise OSError("cannot rename backup to live")
            return replace(src, dst, **kwargs)

        forbidden = (
            "restore_external_pg_lock_state", "cutover_failure_recovery", "rollback_restore_runtime",
            "rebuild_restore_containers", "_restore_recorded_runtime",
        )
        with mock.patch.object(br, "commit_restore_cutover", side_effect=OSError("before commit")), \
                mock.patch.object(br.os, "replace", side_effect=fail_backup_rename), \
                mock.patch.multiple(br, **{name: mock.DEFAULT for name in forbidden}) as recovery:
            code, result = self.restore(host, archive)
        self.assertEqual((code, result["error"]["code"]), (2, "RESTORE_PAYLOAD_ROLLBACK_FAILED"))
        for operation in recovery.values():
            operation.assert_not_called()
        self.assertFalse(any(call[0] == "start" for call in host.docker.calls))
        self.assertFalse(any(doc["State"]["Running"] for doc in host.docker.containers.values()))
        self.assertFalse(any(sql.startswith("GRANT CONNECT") for sql in host.pg.executed))
        tx_id = br.read_restore_fence_state(self.root)["tx_id"]
        backup = br._payload_backup_path(self.root, tx_id)
        self.assertEqual(failed, [backup])
        self.assertFalse(live.exists())
        self.assertEqual((backup / "db" / "data.bin").read_bytes(), b"old")
        self.assertTrue((self.root / br.DATABASE_SWAP_NAME).is_file())
        for path, phase in ((br._run_progress_path(self.root), "verified"),
                            (br._payload_progress_path(self.root), "promoted")):
            journal = json.loads(path.read_text())
            self.assertEqual((journal["tx_id"], journal["phase"]), (tx_id, phase))

        shutil.rmtree(backup)
        evidence = rollback_evidence(self.root)
        sql_start = len(host.pg.executed)
        docker_start = len(host.docker.calls)
        with mock.patch.multiple(br, **{name: mock.DEFAULT for name in forbidden}) as recovery:
            code, result = self.restore(host, archive)
        self.assertEqual(code, 2, result)
        self.assertEqual(result["error"]["code"], "RESTORE_PAYLOAD_ROLLBACK_FAILED")
        for operation in recovery.values():
            operation.assert_not_called()
        for sql in host.pg.executed[sql_start:]:
            self.assertNotRegex(sql, r"(?i)\b(?:DROP DATABASE|ALTER DATABASE .* RENAME|GRANT CONNECT)\b")
        self.assertFalse(any(call[0] == "start" for call in host.docker.calls[docker_start:]))
        self.assertFalse(os.path.lexists(live))
        self.assertEqual(rollback_evidence(self.root), evidence)

    def test_dl136_failed_dump_load_puts_the_original_database_back(self):
        host = ShippedDriverHost(self.root)
        host.load_rc = 3
        code, result = self.restore(host, self.archive(IDENTITY_WITHOUT_BINDING))
        self.assertEqual((code, result["error"]["code"]), (2, "RESTORE_DUMP_LOAD_FAILED"))
        self.assertEqual((host.pg.databases, host.pg.contents), ({"project": 16391}, {"project": "old"}))
        self.assertEqual((self.root / "var-lib-mega2" / "db" / "data.bin").read_bytes(), b"old")
        self.assertTrue(all(doc["State"]["Running"] for doc in host.docker.containers.values()))

    def test_dl136_missing_prerequisites_refuse_before_any_mutation(self):
        unbound = self.archive(IDENTITY_WITHOUT_BINDING)
        cases = [
            ({"MEGA2_RESTORE_ROLES": ""}, "RESTORE_DRIVERS_REQUIRED"),
            ({"MEGA2_PG_HOST": ""}, "RESTORE_DRIVERS_REQUIRED"),
            ({"MEGA2_RESTORE_UNRELATED_DB": ""}, "RESTORE_DRIVERS_REQUIRED"),
        ]
        for env, code in cases:
            with self.subTest(env=env):
                host = ShippedDriverHost(self.root)
                status, result = self.restore(host, unbound, **env)
                self.assertEqual((status, result["error"]["code"]), (2, code))
                self.assert_untouched(host)

    def test_dl136_archive_without_a_dump_refuses_before_any_mutation(self):
        host = ShippedDriverHost(self.root)
        status, result = self.restore(host, self.archive(IDENTITY_WITHOUT_BINDING, dump=None))
        self.assertEqual((status, result["error"]["code"]), (2, "RESTORE_DUMP_MISSING"))
        self.assert_untouched(host)

    def test_dl136_role_without_createdb_refuses_before_any_mutation(self):
        host = ShippedDriverHost(self.root)
        host.pg.owned = False
        status, result = self.restore(host, self.archive(IDENTITY_WITHOUT_BINDING))
        self.assertEqual((status, result["error"]["code"]), (2, "EXTERNAL_PG_CREATEDB_REQUIRED"))
        self.assert_untouched(host)

    def test_dl136_bound_archive_needs_its_target_addresses_first(self):
        host = ShippedDriverHost(self.root, bound=True)
        status, result = self.restore(host, self.archive(IDENTITY_DOC))
        self.assertEqual((status, result["error"]["code"]), (2, "RESTORE_DRIVERS_REQUIRED"))
        self.assertIn("MEGA2_RESTORE_DATABASE_URL", result["error"]["message"])
        self.assert_untouched(host)

    def test_dl136_target_starts_use_the_overridden_address(self):
        host = ShippedDriverHost(self.root, bound=True)
        seen = []

        def run(**params):
            params["start_target"]()
            return {"ok": True, "address": params["target_server_address"]}

        def rebind(_runner, _identity, _target, **options):
            seen.append(options["target_server_address"])

        env = {
            **self.env, "MEGA2_PRODUCTION_ADDRESS": PRODUCTION_ADDRESS, "MEGA2_PRODUCTION_PORT": str(PRODUCTION_PORT),
            "MEGA2_CLONE_ADDRESS": CLONE_ADDRESS, "MEGA2_CLONE_PORT": str(CLONE_PORT),
            "MEGA2_RESTORE_DATABASE_URL": "postgresql://u@h/project",
        }
        options = {"confirm_destroy": True, "assume_yes": True, "archive": str(self.archive(IDENTITY_DOC)),
                   "target_server_address": "198.51.100.77"}
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env), mock.patch.object(br, "LivePg", host.client), \
                mock.patch.object(br.subprocess, "run", host.spawn), \
                mock.patch.object(br.shutil, "which", lambda name: "/usr/bin/" + name), \
                mock.patch.object(br, "run_restore", run), mock.patch.object(br, "restore_identity_rebind", rebind):
            br.restore_entry(options, out=out, err=err)
        self.assertEqual(json.loads(out.getvalue())["address"], "198.51.100.77", err.getvalue())
        self.assertEqual(seen, ["198.51.100.77"])

    def test_dl136_bound_archive_without_the_rebind_primitive_refuses_first(self):
        host = ShippedDriverHost(self.root, bound=True)
        host.runner.run = lambda argv, **_kw: (1, "", "unrecognized subcommand")
        status, result = self.restore(
            host, self.archive(IDENTITY_DOC), MEGA2_PRODUCTION_ADDRESS=PRODUCTION_ADDRESS,
            MEGA2_PRODUCTION_PORT=str(PRODUCTION_PORT), MEGA2_CLONE_ADDRESS=CLONE_ADDRESS,
            MEGA2_CLONE_PORT=str(CLONE_PORT), MEGA2_RESTORE_DATABASE_URL="postgresql://u@h/project",
        )
        self.assertEqual((status, result["error"]["code"]), (2, "MEGA2_IDENTITY_REBIND_UNSUPPORTED"))
        self.assert_untouched(host)

    def test_dl136_database_url_file_is_closed_on_every_exit(self):
        class Crash(Exception):
            pass

        for outcome in ({"ok": True}, br.BackupError("RESTORE_FAILED", "x"), Crash()):
            with self.subTest(outcome=outcome), tempfile.TemporaryFile() as channel:
                seen = []

                def run(**params):
                    seen.append(params["target"]["database_url_channel"].closed)
                    if isinstance(outcome, Exception):
                        raise outcome
                    return outcome

                options = {"confirm_destroy": True, "assume_yes": True, "archive": str(self.archive(IDENTITY_DOC))}
                built = {"target": {"database_url_channel": channel}}
                with mock.patch.object(br, "default_restore_drivers", return_value=built), \
                        mock.patch.object(br, "run_restore", run):
                    try:
                        br.restore_entry(options, out=io.StringIO(), err=io.StringIO())
                    except Crash:
                        pass
                self.assertEqual((seen, channel.closed), ([False], True))

    def test_dl47_missing_clone_image_refuses_before_any_mutation(self):
        for ref in ("postgres:16", br.CLONE_REDIS_IMAGE):
            with self.subTest(ref=ref):
                host = ShippedDriverHost(self.root)
                del host.docker.references[ref]
                status, result = self.restore(host, self.archive(IDENTITY_WITHOUT_BINDING))
                self.assertEqual((status, result["error"]["code"]), (2, "CLONE_DEPENDENCY_MISSING"))
                self.assertIn(ref, result["error"]["message"])
                self.assert_untouched(host)

    def test_dl136_missing_second_image_refuses_before_the_first_tag(self):
        host = ShippedDriverHost(self.root)
        host.docker.images.discard(PIN_IMAGES["rustfs"])
        status, result = self.restore(host, self.archive(IDENTITY_WITHOUT_BINDING))
        self.assertEqual((status, result["error"]["code"]), (2, "ROLLBACK_IMAGE_MISSING"))
        self.assert_untouched(host)

    def test_dl136_compose_managed_postgres_is_refused(self):
        host = ShippedDriverHost(self.root)
        host.docker.containers["mega2-postgres-1"] = container_doc(
            "mega2-postgres-1", PIN_IMAGES["mega2"], service="postgres",
        )
        status, result = self.restore(host, self.archive(IDENTITY_WITHOUT_BINDING))
        self.assertEqual((status, result["error"]["code"]), (2, "RESTORE_DRIVERS_REQUIRED"))
        self.assertIn("external PostgreSQL only", result["error"]["message"])
        self.assert_untouched(host)


class RestoreDatabaseLoaderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.pg = SwapPg({"mega2": 101, "views": 102})
        self.archive = self.root / "a.tar.gz"
        br.write_archive(self.archive, [
            {"name": "pg/%s.export" % name, "data": DUMP_TEXT + name, "mode": 0o600} for name in ("mega2", "views")
        ])
        self.fail_on = None
        patch = mock.patch.object(br, "run_dump_loader", self.run_loader)
        patch.start()
        self.addCleanup(patch.stop)
        self.pg._clone = lambda database: database

    def run_loader(self, target, database, dump, custom, *, code):
        if database == self.fail_on:
            raise KeyboardInterrupt("killed")
        self.assertFalse(custom)
        self.pg.contents[target] = Path(dump).read_text(encoding="utf-8")

    def loader(self, tx_id="tx-load"):
        return br.RestoreDatabaseLoader(self.pg, self.root, tx_id, self.archive, ["mega2", "views"])

    def test_dl136_revert_restores_every_original_by_oid(self):
        self.loader().load()
        self.assertEqual(self.pg.contents["views"], DUMP_TEXT + "views")
        self.assertEqual(len(self.pg.databases), 4)
        self.assertTrue(self.loader().revert())
        self.assertEqual(self.pg.databases, {"mega2": 101, "views": 102})
        self.assertEqual(self.pg.contents, {"mega2": "old", "views": "old"})
        self.assertFalse(self.loader().revert())

    def test_dl136_commit_drops_only_the_originals(self):
        self.loader().load()
        self.assertTrue(self.loader().commit())
        self.assertEqual(sorted(self.pg.databases), ["mega2", "views"])
        self.assertNotIn(101, self.pg.databases.values())
        self.assertFalse(self.loader().commit())

    def test_dl136_interrupted_load_is_reverted_by_the_next_attempt(self):
        self.fail_on = "views"
        with self.assertRaises(KeyboardInterrupt):
            self.loader().load()
        with self.assertRaises(br.BackupError) as caught:
            self.loader("tx-other").revert()
        self.assertEqual(caught.exception.code, "RESTORE_DATABASE_JOURNAL")
        self.fail_on = None
        self.loader().load()
        self.assertEqual(len(self.pg.databases), 4)
        self.assertTrue(self.loader().revert())
        self.assertEqual(self.pg.databases, {"mega2": 101, "views": 102})

    def test_dl136_revert_never_drops_the_replacement_of_a_lost_original(self):
        self.loader().load()
        for name in [name for name, oid in self.pg.databases.items() if oid == 101]:
            del self.pg.databases[name]
        with self.assertRaises(br.BackupError) as caught:
            self.loader().revert()
        self.assertEqual(caught.exception.code, "RESTORE_DATABASE_REVERT_FAILED")
        self.assertIn("mega2", self.pg.databases)


class LiveClientTests(unittest.TestCase):
    """The shipped process drivers, against real child processes."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.bin = Path(self.tmp.name)
        patch = mock.patch.dict(os.environ, {"PATH": "%s:/usr/bin:/bin" % self.bin, "PGPASSWORD": "inherited"})
        patch.start()
        self.addCleanup(patch.stop)
        self.pg = br.LivePg(host="db", port=5432, user="control")

    def program(self, name, body):
        path = self.bin / name
        path.write_text("#!%s -B\nimport os, sys\n%s" % (sys.executable, body), encoding="utf-8")
        path.chmod(0o755)

    def test_dl136_placeholders_and_parameters_must_agree(self):
        self.assertEqual(
            br.bind_pg_params("SELECT %s, %s, %s, %s", ("o'k", None, True, ["a", "b'c"])),
            "SELECT 'o''k', NULL, TRUE, ARRAY['a','b''c']::text[]",
        )
        self.assertEqual(br.bind_pg_params("SELECT %s", ("literal %s",)), "SELECT 'literal %s'")
        for params in ((), ("a", "b", "c")):
            with self.assertRaises(br.BackupError) as caught:
                br.bind_pg_params("SELECT %s, %s", params)
            self.assertEqual(caught.exception.code, "EXTERNAL_PG_BIND_INVALID")

    def test_dl136_sql_travels_on_stdin_and_rows_are_typed(self):
        self.program("psql", """
script = sys.stdin.read()
open(%r, "w").write(repr((sys.argv[1:], script, os.environ.get("PGOPTIONS"))))
marker = script.split("\\\\echo ")[1].split("\\n")[0]
print("datid|oid\\nname|text\\n" + marker)
print('[{"datid": "4294967295", "name": "7"}]')
""" % str(self.bin / "seen"))
        rows = self.pg._clone("mega2", readonly=True).query("SELECT datid, name FROM x WHERE a = %s", ("s3cret",))
        self.assertEqual(rows, [{"datid": 4294967295, "name": "7"}])
        argv, script, options = ast.literal_eval((self.bin / "seen").read_text())
        self.assertNotIn("s3cret", " ".join(argv))
        self.assertIn("a = 's3cret'", script)
        self.assertEqual(argv[argv.index("-d") + 1], "mega2")
        self.assertIn("default_transaction_read_only=on", options)

    def test_dl136_failed_or_truncated_psql_output_is_not_an_empty_result(self):
        self.program("psql", "sys.stderr.write('FATAL: no pg_hba.conf entry'); sys.exit(2)\n")
        with self.assertRaises(br.BackupError) as caught:
            self.pg.query("SELECT 1")
        self.assertIn("no pg_hba.conf entry", str(caught.exception))
        self.program("psql", "sys.stdin.read()\n")
        with self.assertRaises(br.BackupError) as caught:
            self.pg.query("SELECT 1")
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_CATALOG_UNREADABLE")

    def test_dl136_missing_client_is_reported(self):
        os.environ["PATH"] = str(self.bin)
        with self.assertRaises(br.BackupError) as caught:
            self.pg.query("SELECT 1")
        self.assertEqual(caught.exception.code, "RESTORE_PG_CLIENT_MISSING")

    def test_dl136_url_password_stays_out_of_argv(self):
        client = br.live_pg_from_url("postgres://trial:p%40ss@h:6000/views?sslmode=require")
        self.assertEqual((client.host, client.port, client.user, client.database), ("h", "6000", "trial", "views"))
        self.assertNotIn("p@ss", " ".join(client.command()))
        env = client._clone("other").environment()
        self.assertEqual((env["PGPASSWORD"], env["PGSSLMODE"]), ("p@ss", "require"))
        with self.assertRaises(br.BackupError):
            br.live_pg_from_url("postgres://trial@h/views?host=elsewhere")

    def test_dl136_docker_driver_passes_input_and_environment(self):
        self.program("docker", "print(sys.argv[1:], sys.stdin.read(), os.environ.get('EXTRA')); sys.exit(4)\n")
        docker = br.LiveDocker()
        self.assertEqual(docker.run(["a", 1], input="in", env={"EXTRA": "x"}), (4, "['a', '1'] in x\n", ""))
        self.assertEqual(docker.run(["b"], input=b"raw")[1], "['b'] raw None\n")
        with tempfile.TemporaryFile() as handle:
            handle.write(b"file")
            handle.seek(0)
            self.assertEqual(docker.run(["c"], input=handle)[1], "['c'] file None\n")


RESTORE_CHILD = """
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from deploy_local.py import backup_restore as br
from tests import test_restore_pinning_and_commit_cli as fixture
root = Path(sys.argv[2])
arguments, docker, _pg, _runner = fixture.restore_arguments(str(root))
inner = docker.run
def run(argv, **kwargs):
    if argv[0] == "tag":
        (root / "held").write_text("x")
        while not (root / "release").exists():
            time.sleep(0.02)
    return inner(argv, **kwargs)
docker.run = run
br.run_restore(**arguments)
print("committed")
"""


class RestoreEntrySerializationTests(unittest.TestCase):
    def test_dl47_second_process_is_refused_until_the_first_restore_ends(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = str(Path(tmp).resolve())
            scripts = str(Path(__file__).resolve().parents[1])
            child = subprocess.Popen(
                [sys.executable, "-B", "-c", RESTORE_CHILD, scripts, tmp],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                deadline = time.monotonic() + 30
                while not (Path(tmp) / "held").exists() and child.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue((Path(tmp) / "held").exists())
                before = sorted(path.name for path in Path(tmp).iterdir())
                arguments, docker, pg, _runner = restore_arguments(tmp, resume=True)
                with self.assertRaises(br.BackupError) as caught:
                    br.run_restore(**arguments)
                self.assertEqual(caught.exception.code, "RESTORE_IN_PROGRESS")
                self.assertEqual((docker.tags, pg.executed), ({}, []))
                self.assertEqual(sorted(path.name for path in Path(tmp).iterdir()), before)
            finally:
                (Path(tmp) / "release").write_text("x", encoding="utf-8")
                out, err = child.communicate(timeout=30)
            self.assertEqual((child.returncode, out.strip()), (0, "committed"), err)

    def test_dl106_identity_is_not_accepted_as_its_own_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            arguments, docker, pg, _runner = restore_arguments(tmp, source_identity=None)
            with self.assertRaises(br.BackupError) as caught:
                br.run_restore(**arguments)
            self.assertEqual(caught.exception.code, "ARCHIVE_ANCHOR_MISSING")
            self.assertEqual((docker.tags, pg.executed), ({}, []))


class RestoreRecoveryLayerTests(unittest.TestCase):
    def test_dl121_staging_failure_recovers_exactly_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            arguments, docker, pg, _runner = restore_arguments(tmp)
            failure = br.BackupError("STAGING_BROKEN", "disk full")
            with mock.patch.object(br, "extract_promotable", side_effect=failure) as staged:
                with self.assertRaises(br.BackupError) as caught:
                    br.run_restore(**arguments)
            self.assertEqual(staged.call_count, 1)
            self.assertIn("disk full", str(caught.exception))
            grants = [sql for sql in pg.executed if sql.startswith("GRANT CONNECT")]
            self.assertEqual(len(grants), len(set(grants)), grants)
            self.assertEqual(len(grants), 1)
            rebuilt = [call[-1] for call in docker.calls if call[0] == "compose" and "--force-recreate" in call]
            self.assertEqual(sorted(rebuilt), ["mega2", "rustfs"])
            self.assertTrue(all(doc["State"]["Running"] for doc in docker.containers.values()))

    def test_dl76_foreign_target_generation_is_not_adopted_on_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_manifest(tmp, generation=3)
            docker = FullDocker()
            with mock.patch.object(br._manifest_module(), "commit_generation", side_effect=OSError("killed")):
                with self.assertRaises(OSError):
                    cutover(tmp, manifest, "tx-foreign-gen", docker=docker)
            write_manifest(tmp, generation=4)
            before = manifest.read_bytes()
            docker.calls.clear()
            with self.assertRaises(br.BackupError) as caught:
                cutover(tmp, manifest, "tx-foreign-gen", docker=docker)
            self.assertEqual(caught.exception.code, "RESTORE_GENERATION_MISMATCH")
            self.assertEqual(manifest.read_bytes(), before)
            self.assertFalse(any(call[0] == "tag" for call in docker.calls))
            self.assertFalse((Path(tmp) / br.PINNED_OVERRIDE_NAME).exists())
