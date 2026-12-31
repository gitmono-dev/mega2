"""DL-69: candidate digest lock, zero-delta fast path and verify-clone."""
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import updater


def _isolated_update(argv):
    with tempfile.TemporaryDirectory() as raw:
        home = Path(raw)
        os.chmod(home, 0o700)
        env = os.environ.copy()
        env.update({
            "HOME": str(home),
            "TMPDIR": str(home),
            "MEGA2_DEPLOY_DIR": str(home),
            "MEGA2_PROJECT": "mega2",
        })
        for key in (
            "MEGA2_UPDATE_PG_DSN",
            "MEGA2_PG_DSN",
            "MEGA2_UPDATE_CANDIDATE_DIGEST",
            "MEGA2_UPDATE_CANDIDATES",
        ):
            env.pop(key, None)
        return subprocess.run(argv, capture_output=True, text=True, env=env)


def arm_switch(spec, docker, pg, root, helpers=(), subphase="stage_b_mutating", completed=True):
    fence = updater.new_fence(spec)
    fence["subphase"] = subphase
    fence["stage_b_helpers"] = list(helpers)
    fence["website_db_init_completed"] = completed
    fence["candidate_image_id"] = spec["candidate_image_id"]
    fence["outbox_fingerprint"] = pg.outbox_fingerprint()
    updater.write_fence(root, fence)
    for name in helpers:
        docker.containers[name] = updater.make_container(name)
    for db in spec["apply_order"]:
        pg.execute("REVOKE CONNECT ON DATABASE %s FROM PUBLIC, mega_app" % db, [db])
    return fence


class Dl69Tests(unittest.TestCase):
    def test_dl69_digest_lock_across_three_stages(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            arm_switch(spec, docker, pg, root)
            result = updater.prepare_commit(spec, root, docker, pg)
            self.assertEqual(result["observations"]["stage_a"], {"mega2": spec["candidate_image_id"]})
            self.assertEqual(result["observations"]["before_start"], {"mega2": spec["candidate_image_id"]})
            self.assertEqual(result["observations"]["start"], {"mega2": spec["candidate_image_id"]})
            self.assertTrue(updater.load_fence(root)["commit_prepared"])

    def test_dl69_drift_message_names_update_path(self):
        spec, docker, pg = updater.open_world()
        observations = {stage: spec["candidate_image_id"] for stage in ("stage_a", "before_start", "start")}
        observations["before_start"] = spec["old_image_id"]
        with self.assertRaises(updater.UpdateError) as caught:
            updater.assert_digest_locked(spec, observations)
        self.assertEqual(caught.exception.code, "IMAGE_DRIFT_BLOCKED")
        self.assertIn("update", caught.exception.message)
        self.assertIn("deploy-local.sh update", caught.exception.message)
        with tempfile.TemporaryDirectory() as root:
            arm_switch(spec, docker, pg, root)
            fence = updater.load_fence(root)
            fence["candidate_image_id"] = spec["old_image_id"]
            updater.write_fence(root, fence)
            with self.assertRaises(updater.UpdateError) as drifted:
                updater.prepare_commit(spec, root, docker, pg)
            self.assertEqual(drifted.exception.code, "IMAGE_DRIFT_BLOCKED")
            self.assertIn("deploy-local.sh update", drifted.exception.message)
        for stage in ("stage_a", "before_start", "start"):
            with tempfile.TemporaryDirectory() as root:
                arm_switch(spec, docker, pg, root)
                bad = {name: {"mega2": spec["candidate_image_id"]} for name in ("stage_a", "before_start", "start")}
                bad[stage] = {"mega2": spec["old_image_id"]}
                with self.assertRaises(updater.UpdateError) as stage_drift:
                    updater.prepare_commit(spec, root, docker, pg, bad)
                self.assertEqual(stage_drift.exception.code, "IMAGE_DRIFT_BLOCKED")

    def test_dl69_each_service_is_compared_with_its_own_image(self):
        website = "sha256:" + "8" * 64
        images = {"mega2": updater.CANDIDATE_IMAGE, "megaui-next": website}

        def world():
            services = [updater.make_container("mega2"), updater.make_container("megaui-next")]
            for svc in services:
                svc["candidate_image_id"] = images[svc["name"]]
            spec, docker, pg = updater.open_world(services=services)
            docker.images.add(website)
            for name, image in images.items():
                docker.tags["mega2-candidate/mega2/%s:tx001" % name] = image
            return spec, docker, pg

        spec, docker, pg = world()
        with tempfile.TemporaryDirectory() as root:
            arm_switch(spec, docker, pg, root)
            updater.write_fence(root, dict(updater.load_fence(root), candidate_images=images))
            result = updater.prepare_commit(spec, root, docker, pg)
            self.assertEqual(result["observations"], dict.fromkeys(("stage_a", "before_start", "start"), images))
        # The engine image is right each time. Only the website drifts.
        for stage in ("stage_a", "tag", "swapped"):
            spec, docker, pg = world()
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as root:
                arm_switch(spec, docker, pg, root)
                frozen = dict(images)
                if stage == "stage_a":
                    frozen["megaui-next"] = updater.CANDIDATE_IMAGE
                elif stage == "tag":
                    docker.tags["mega2-candidate/mega2/megaui-next:tx001"] = updater.CANDIDATE_IMAGE
                else:
                    for name, other in (("mega2", "megaui-next"), ("megaui-next", "mega2")):
                        docker.tags["mega2-candidate/mega2/%s:tx001" % name] = images[other]
                updater.write_fence(root, dict(updater.load_fence(root), candidate_images=frozen))
                with self.assertRaises(updater.UpdateError) as caught:
                    updater.prepare_commit(spec, root, docker, pg)
                self.assertEqual(caught.exception.code, "IMAGE_DRIFT_BLOCKED")
                self.assertNotIn("commit_prepared", {k for k, v in updater.load_fence(root).items() if v})

    def test_dl69_zero_delta_restore_entries_empty(self):
        storage = updater.data_restore_entries(
            updater.base_spec(mode="storage-only", delta=0, needs_mega2_migration=False, evidence="stamp_match")
        )
        megaui = updater.data_restore_entries(
            updater.base_spec(
                mode="megaui",
                delta=0,
                needs_mega2_migration=False,
                needs_website_db_init_change=False,
                evidence="stamp_match",
                website_evidence="stamp_match",
            )
        )
        self.assertEqual(storage, [])
        self.assertEqual(megaui, [])
        spec, docker, pg = updater.open_world(mode="storage-only", delta=0)
        with tempfile.TemporaryDirectory() as root:
            arm_switch(spec, docker, pg, root, subphase="fencing_services_and_db")
            result = updater.prepare_commit(spec, root, docker, pg)
            self.assertEqual(result["restore_entries"], [])
            self.assertEqual(pg.production_restores, 0)
            self.assertNotIn("website-db-init", result["text"])

    def test_dl69_helpers_gone_before_switch(self):
        spec, docker, pg = updater.open_world()
        names = ["mega2-stage-b-pg-tx001", "mega2-stage-b-website-tx001"]
        with tempfile.TemporaryDirectory() as root:
            arm_switch(spec, docker, pg, root, helpers=names)
            result = updater.prepare_commit(spec, root, docker, pg)
            self.assertEqual(result["helpers"], [])
            self.assertFalse(any(name in docker.containers for name in names))
            arm_switch(spec, docker, pg, root, helpers=["mega2"])
            with self.assertRaises(updater.UpdateError):
                updater.prepare_commit(spec, root, docker, pg)
            self.assertIn("mega2", docker.containers)

    def test_dl69_lock_held_until_writes_open(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            arm_switch(spec, docker, pg, root, subphase="fencing_services_and_db")
            self.assertTrue(updater._catalog_lock_held(pg, spec))
            result = updater.prepare_commit(spec, root, docker, pg)
            self.assertTrue(result["lock_held"])
            self.assertEqual(pg.grants, [])
            pg.execute("GRANT CONNECT ON DATABASE %s TO PUBLIC" % spec["apply_order"][0], [spec["apply_order"][0]])
            with self.assertRaises(updater.UpdateError) as released:
                updater.prepare_commit(spec, root, docker, pg)
            self.assertEqual(released.exception.code, "UPDATE_PRECHECK_FAILED")
            arm_switch(spec, docker, pg, root)
            original = pg.outbox_fingerprint

            def release_during():
                pg.execute("GRANT CONNECT ON DATABASE mega TO PUBLIC", ["mega"])
                return original()

            pg.outbox_fingerprint = release_during
            with self.assertRaises(updater.UpdateError) as interrupted:
                updater.prepare_commit(spec, root, docker, pg)
            self.assertEqual(interrupted.exception.code, "UPDATE_PRECHECK_FAILED")

    def test_dl69_verify_clone_outbox_unchanged(self):
        spec, docker, pg = updater.open_world()
        pg.clone_outbox_writes = [("sent by the candidate",)]
        with self.assertRaises(updater.UpdateError) as clone:
            updater.verify_clone(pg, spec, docker)
        self.assertEqual(clone.exception.message, "verify-clone outbox changed")
        self.assertTrue(pg.clones[-1].closed)
        for subphase in ("fencing_services_and_db",):
            spec, docker, pg = updater.open_world()
            with tempfile.TemporaryDirectory() as root:
                arm_switch(spec, docker, pg, root, subphase=subphase)
                pg.outbox = [("changed behind the fence",)]
                with self.assertRaises(updater.UpdateError) as caught:
                    updater.prepare_commit(spec, root, docker, pg)
                self.assertEqual(caught.exception.message, "production outbox changed behind the fence")
                self.assertNotIn("commit_prepared", updater.load_fence(root))
                fence = updater.load_fence(root)
                del fence["outbox_fingerprint"]
                updater.write_fence(root, fence)
                with self.assertRaises(updater.UpdateError) as missing:
                    updater.prepare_commit(spec, root, docker, pg)
                self.assertEqual(missing.exception.message, "outbox fingerprint is missing")

    def test_dl69_candidate_tag_is_read_again_before_the_start(self):
        for drift_at in (1, 2):
            spec, docker, pg = updater.open_world()
            tag = "mega2-candidate/mega2/mega2:tx001"
            docker.tags[tag] = spec["candidate_image_id"]
            with tempfile.TemporaryDirectory() as root:
                arm_switch(spec, docker, pg, root, subphase="fencing_services_and_db")
                fence = updater.load_fence(root)
                fence["candidate_images"] = {"mega2": spec["candidate_image_id"]}
                updater.write_fence(root, fence)
                original = updater._candidate_ids
                reads = []

                def drifting(spec_arg, docker_arg):
                    reads.append(1)
                    if len(reads) == drift_at:
                        docker.tags[tag] = spec["old_image_id"]
                    return original(spec_arg, docker_arg)

                with mock.patch.object(updater, "_candidate_ids", side_effect=drifting):
                    with self.assertRaises(updater.UpdateError) as caught:
                        updater.prepare_commit(spec, root, docker, pg)
                self.assertEqual(caught.exception.code, "IMAGE_DRIFT_BLOCKED")
                self.assertIn("at %s" % ("before_start" if drift_at == 1 else "start"), caught.exception.message)

    def test_dl69_latest_untouched(self):
        spec, docker, pg = updater.open_world()
        preserved = "sha256:" + ("d" * 64)
        docker.tags["other/project:latest"] = preserved
        with tempfile.TemporaryDirectory() as root:
            pulled = updater.pull_candidates(spec, docker, root)
            self.assertEqual(pulled["latest_mutations"], [])
            arm_switch(spec, docker, pg, root)
            result = updater.prepare_commit(spec, root, docker, pg)
            self.assertEqual(result["latest_mutations"], [])
            listed = updater._image_ls_map(docker)
            self.assertEqual(listed["other/project:latest"], preserved)
            self.assertFalse(any(argv and str(argv[-1]).endswith(":latest") for argv in docker.calls))
            original = docker.run

            def retag(argv=None, *extra):
                rc, out, err = original(argv, *extra)
                parts = list(argv or []) + list(extra)
                if parts and parts[0] in {"image", "inspect"}:
                    docker.calls.append(["tag", spec["candidate_image_id"], "genedna/mega2:latest"])
                return rc, out, err

            docker.run = retag
            for tag in list(docker.tags):
                if tag.startswith("mega2-candidate/"):
                    docker.tags.pop(tag, None)
            arm_switch(spec, docker, pg, root)
            with self.assertRaises(updater.UpdateError) as caught:
                updater.prepare_commit(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "LATEST_TAG_MUTATED")

    def test_dl69_website_command_is_exit_zero(self):
        self.assertEqual(updater.website_command(), ["/bin/sh", "-c", "exit 0"])
        text = updater.render_steady_pin(updater.base_spec())
        self.assertEqual(text.count("  website-db-init:"), 1)
        self.assertIn('command: ["/bin/sh", "-c", "exit 0"]', text)
        self.assertIn("pull_policy: never", text)
        self.assertIn("env_file: !override []", text)
        self.assertIn("environment: !override {}", text)
        self.assertNotIn(":latest", text)
        listed = updater.base_spec(services=[
            updater.make_container("mega2"),
            updater.make_container("website-db-init"),
        ])
        merged = updater.render_steady_pin(listed)
        self.assertEqual(merged.count("  website-db-init:"), 1)
        self.assertIn(listed["candidate_image_id"], merged)
        storage = updater.render_steady_pin(updater.base_spec(mode="storage-only"))
        self.assertNotIn("website-db-init", storage)
        with self.assertRaises(ValueError):
            updater._compose().render_update_pinned_override({"mega2": "genedna/mega2:1.4.0"})

    def test_dl69_cli_stays_closed(self):
        self.assertTrue(updater.UPDATE_CLI_OPEN)
        sh = Path(__file__).resolve().parents[2] / "scripts" / "deploy_local" / "sh_40_ops.sh"
        plain = _isolated_update(["bash", str(sh), "update"])
        self.assertNotEqual(plain.returncode, 0)
        self.assertNotIn("UPDATE_NOT_YET_ENABLED", plain.stdout + plain.stderr)
        self.assertIn("UPDATE_PRECHECK_FAILED", plain.stdout + plain.stderr)


class ShellEntryPointTests(unittest.TestCase):
    """`sh_40_ops.sh` keeps `update` wired into the updater module."""

    def test_dl69_update_entry_point_dispatches(self):
        sh = Path(__file__).resolve().parents[2] / "scripts" / "deploy_local" / "sh_40_ops.sh"
        checked = subprocess.run(["bash", str(sh), "update", "--check"], capture_output=True, text=True)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertIn("UPDATE_CHECK_READONLY", checked.stdout)
        self.assertNotIn("UPDATE_CHECK_NOT_YET_ENABLED", checked.stdout + checked.stderr)
        self.assertTrue(updater.UPDATE_CLI_OPEN)
        closed = _isolated_update(["bash", str(sh), "update"])
        self.assertNotEqual(closed.returncode, 0, closed.stderr)
        self.assertNotIn("UPDATE_NOT_YET_ENABLED", closed.stdout + closed.stderr)
        self.assertIn("UPDATE_PRECHECK_FAILED", closed.stdout + closed.stderr)
        self.assertNotIn("UPDATE_DRY_RUN_PREFLIGHT", closed.stdout + closed.stderr)
