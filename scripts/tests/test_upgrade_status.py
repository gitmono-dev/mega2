"""Distinguish removed upgrade tasks from missing deployment services."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import manifest
from tests.test_authority_guards_and_repair import FakeDocker, hexid


class UpgradeStatusTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.doc = manifest.new_manifest("deploy", "example", self.root)
        self.docker = FakeDocker()
        self.image = hexid("held")
        for name in ("mega2", "mega2-data-migrate", "mega2-snowflake-cutover"):
            self.doc["pinned_images"][name] = {"image_id": self.image, "image_ref": "mega2:1"}
            self.docker.pin_image("example", name, self.image)
        self.app = self.docker.add_project_container("example", "mega2", self.image)
        (self.root / "image.id").write_text("sha256:" + self.image + "\n")
        (self.root / "snowflake.json").write_text(
            '{"db":"a1","identity":{"run_id":"example"},"generation":"11111111-2222-3333-4444-555555555555"}'
        )

    def status(self, **kwargs):
        return manifest.deployment_status(self.doc, docker=self.docker, **kwargs)

    def test_cleaned_jobs_require_the_completed_deployment(self):
        self.assertEqual(self.status()["overall"], "in_sync")
        (self.root / "image.id").write_text(hexid("stale"))
        self.assertEqual(self.status()["overall"], "drift")
        (self.root / "image.id").write_text(self.image)
        (self.root / "snowflake.json").write_text("{}")
        self.assertEqual(self.status()["overall"], "drift")
        (self.root / "snowflake.json").unlink()
        self.assertEqual(self.status()["services"]["mega2-snowflake-cutover"]["classification"], "container_missing")

    def test_cleaned_jobs_still_check_tags_and_config(self):
        job = "mega2-data-migrate"
        report = self.status(config_refs={job: "mega2:other"})
        self.assertEqual(report["services"][job]["classification"], "config_ref_drift")
        self.docker.pin_image("example", job, hexid("redirected"))
        self.assertEqual(self.status()["services"][job]["classification"], "current_tag_redirected")

    def test_failed_job_and_missing_initializer_are_not_cleaned_jobs(self):
        job = "mega2-data-migrate"
        cid = self.docker.add_project_container("example", job, self.image, running=False)
        row = self.docker.containers[cid]
        row["HostConfig"]["RestartPolicy"]["Name"] = "no"
        row["State"].update(Status="exited", ExitCode=1)
        self.assertEqual(self.status()["services"][job]["classification"], "container_exit_failed")
        row["State"]["ExitCode"] = 0
        self.assertEqual(self.status()["overall"], "in_sync")
        self.doc["pinned_images"]["website-db-init"] = {"image_id": self.image, "image_ref": "init:1"}
        self.docker.pin_image("example", "website-db-init", self.image)
        self.assertEqual(self.status()["services"]["website-db-init"]["classification"], "container_missing")

    def test_missing_application_does_not_confirm_cleanup(self):
        del self.docker.containers[self.app]
        report = self.status()
        for row in report["services"].values():
            self.assertEqual(row["classification"], "container_missing")
