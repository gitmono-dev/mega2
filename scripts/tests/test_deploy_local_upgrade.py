"""Exercise the guarded upgrade without a Docker daemon or any user state."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import compose_gen, secrets_mgr as sm, upgrade


def template_init_command(template):
    # Both stock templates use a JSON array for the image's locked migrator.
    service = template.read_text(encoding="utf-8").split("\n  website-db-init:\n", 1)[1]
    command = service.split("\n    command: ", 1)[1].splitlines()[0]
    return json.loads(command)


def upgrade_jobs(image="mega2:1"):
    """Compose fixtures used by non-interactive install tests."""
    return {
        "mega2-data-migrate": {"image": image},
        "mega2-snowflake-cutover": {
            "image": image,
            "profiles": ["upgrade"],
            "command": ["service", "migrate", "--confirm-snowflake-cutover"],
        },
    }


class UpgradeTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(os.umask, os.umask(0o077))
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name) / "example"
        self.state.mkdir(mode=0o700)
        self.db = "a1"
        self.generation = "11111111-2222-3333-4444-555555555555"
        self.identity = {"redis": ["redis-id"], "postgres": ["pg-id"], "run_id": "a" * 40}
        self.events = []
        self.image = "sha256:" + "a" * 64
        self.model = {"name": "example", "services": {}, "volumes": {}}
        for service, target in (("mega2", "/var/lib/mega2"), ("postgres", "/var/lib/postgresql"),
                                ("rustfs", "/data"), ("redis", "/data"), ("mega2-data-migrate", "/var/lib/mega2")):
            source = "mega2" if service == "mega2-data-migrate" else service
            self.model["volumes"][source] = {"name": "example_" + source}
            self.model["services"][service] = {
                "image": "mega2-active/example/" + service + ":current",
                "volumes": [{"type": "volume", "source": source, "target": target}],
            }
        self.model["services"]["mega2-snowflake-cutover"] = {"profiles": ["upgrade"], "image": "cutover:current"}
        for name in ("megaui-next", "megaui-collab", "website-db-init", "rustfs-init"):
            self.model["services"][name] = {}
        self.args = ("docker", "--host", "unix:///tmp/fake", "compose", "-p", "example",
                     "--", "up", "--pull", "never", "-d", "--no-deps", "--wait", "mega2")
        self.patch(patch.dict(os.environ, {}, clear=True))
        self.patch(patch.object(upgrade, "_DOCKER", ("docker",)))
        self.patch(patch.object(upgrade, "engine", return_value=""))
        self.inspect = self.patch(patch.object(upgrade, "inspect_resource", return_value={"Id": self.image}))
        self.patch(patch.object(upgrade, "project_container", return_value={"Image": self.image}))
        self.patch(patch.object(upgrade, "redis_state", return_value=self.identity))
        self.patch(patch.object(upgrade, "matches_generation", return_value=True))
        self.patch(patch.object(upgrade, "run_job", side_effect=self.job))
        self.patch(patch.object(subprocess, "check_output", side_effect=self.compose))

    def patch(self, operation):
        self.addCleanup(operation.stop)
        return operation.start()

    def compose(self, argv, **kwargs):
        self.assertEqual(argv[:4], ["docker", "--host", "unix:///tmp/fake", "compose"])
        if "config" in argv:
            self.assertIn("upgrade", argv)
            return json.dumps(self.model)
        self.assertNotIn("pull", argv)
        self.events.append(tuple(argv[6:]))
        return ""

    def job(self, compose, project, service, image, *args):
        self.assertEqual((project, image), ("example", self.image))
        self.events.append((service, *args))
        return f"snowflake_db_id={self.db} snowflake_generation={self.generation}"

    def install(self, action):
        return upgrade.start_stack(self.state, "example", action, "", "1", "1", *self.args)

    def test_first_install_and_retained_generation(self):
        self.assertEqual(self.install("create"), 0)
        self.assertEqual([step[0] for step in self.events],
                         ["up", "mega2-data-migrate", "mega2-snowflake-cutover", "up", "up", "up", "up", "up"])
        self.assertEqual(self.events[0][-2:], ("postgres", "redis"))
        self.assertEqual(self.events[5][-1], "mega2")
        self.assertEqual(self.events[6][-1], "website-db-init")
        self.assertIn("--exit-code-from", self.events[6])
        self.assertNotIn("--rm", self.events[6])
        self.assertEqual(self.events[7][-2:], ("megaui-collab", "megaui-next"))
        self.assertEqual(json.loads((self.state / "snowflake.json").read_text())["generation"], self.generation)
        self.events.clear()
        self.assertEqual(self.install("keep"), 0)
        self.assertNotIn("mega2-snowflake-cutover", [step[0] for step in self.events])

    def test_changed_redis_fences_existing_writers_before_refusing(self):
        self.assertEqual(self.install("create"), 0)
        receipt = self.state / "snowflake.json"
        before = receipt.read_bytes()
        self.events.clear()
        self.identity["run_id"] = "b" * 40
        upgrade.engine.side_effect = lambda *args: "existing" if args[:2] == ("ps", "-aq") else ""
        self.assertNotEqual(self.install("keep"), 0)
        self.assertEqual(self.events, [("stop", "megaui-next", "megaui-collab", "mega2")])
        self.assertEqual(receipt.read_bytes(), before)

    def test_recovery_and_join_require_bound(self):
        os.environ["MEGA2_DEPLOY_JOIN_GENERATION"] = self.generation
        self.assertNotEqual(self.install("keep"), 0)
        self.assertFalse(self.events)
        os.environ["MEGA2_DEPLOY_RECOVER_THROUGH_MS"] = "123456"
        self.assertEqual(self.install("keep"), 0)
        self.assertEqual(self.events[1][-4:], ("--recover-snowflake-through", "123456",
                                               "--join-snowflake-generation", self.generation))

    def test_wrong_image_or_unrecognized_generation_stops_before_startup(self):
        self.inspect.side_effect = lambda _, ref: {"Id": "other" if ref == "cutover:current" else self.image}
        self.assertNotEqual(self.install("create"), 0)
        self.assertFalse(self.events)
        self.inspect.side_effect = None
        self.assertNotEqual(self.install("keep"), 0)
        self.assertFalse(self.events)

    def test_gateway_rejects_group_readable_credentials(self):
        path = self.state / "sample"
        path.write_text("fake")
        path.chmod(0o640)
        with self.assertRaises(ValueError):
            upgrade.private_source(path)
        path.chmod(0o600)
        upgrade.private_source(path)

    def test_shared_upgrade_credentials_validate_on_reinstall(self):
        service = "mega2-snowflake-cutover"
        app = self.model["services"]["mega2"]
        job = self.model["services"][service]
        job.update(image=app["image"], command=["service", "migrate", "--confirm-snowflake-cutover"])
        name = "mega2-secrets"
        self.model["volumes"][name] = {"external": True, "name": name + "-" + "a" * 32}
        for spec in (app, job):
            spec.setdefault("volumes", []).append({
                "type": "volume", "source": name, "target": "/run/secrets",
                "read_only": True, "volume": {"nocopy": True},
            })
        key = "MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY"
        env = {"mega2": {key: "fixture-only"}}
        env_path = self.state / "mega2.env"
        env_path.write_text(key + "=fixture-only\n")
        env_path.chmod(0o600)
        secured = compose_gen.secure_compose(self.model, self.state, env)
        sm._verify_compose_env_paths(secured, self.state, set(env))
        path = self.state / "deploy-local.compose.yml"

        def changed():
            path.write_text(json.dumps(secured))
            path.chmod(0o600)
            return sm._compose_overlay_noncanonical(self.state, set(env), require_all_expected=True)

        self.assertFalse(changed())
        saved = secured["services"][service]
        self.assertEqual(saved["environment"][key], "$${file:/run/secrets/rustfs-secret}")
        with patch.dict(saved["environment"], {key: "inline-secret"}):
            self.assertTrue(changed())
        with patch.dict(saved["volumes"][0], read_only=False):
            self.assertTrue(changed())
        with patch.dict(saved["env_file"][0], path=str(self.state / "other.env")):
            self.assertTrue(changed())
        with patch.dict(saved, command=["other"]):
            self.assertTrue(changed())

    def test_external_upgrade_preflight_and_manual_cutover(self):
        values = {"deployment.project_name": "example", "compose.file": "external.json"}
        fixture = {"services": {"mega2": {"image": "mega2:1"}, **upgrade_jobs()}}
        fixture["services"]["mega2"]["volumes"] = [
            {"type": "volume", "source": "app-data", "target": "/var/lib/mega2"}]
        for name in ("mega2", "mega2-snowflake-cutover"):
            fixture["services"][name]["environment"] = {"MEGA_SNOWFLAKE_REQUIRE_V2_CUTOVER": "false"}
        with patch.object(sm, "quiet", return_value=json.dumps(fixture)) as run:
            model = sm._external_upgrade_model(values)
            self.assertIn("upgrade", run.call_args[0][0])
            model = compose_gen.external_compose(model, self.state, {"mode": "storage-only"}, {})
            app = model["services"]["mega2"]
            self.assertEqual(app["depends_on"]["mega2-data-migrate"]["condition"],
                             "service_completed_successfully")
            self.assertNotIn("mega2-snowflake-cutover", app["depends_on"])
            self.assertEqual(app["volumes"], model["services"]["mega2-data-migrate"]["volumes"])
            self.assertEqual(app["volumes"][0]["type"], "volume")
            for name in ("mega2", "mega2-snowflake-cutover"):
                self.assertEqual(model["services"][name]["environment"]["MEGA_SNOWFLAKE_REQUIRE_V2_CUTOVER"],
                                 "true")
        for missing in upgrade_jobs():
            with self.subTest(missing=missing):
                broken = {"services": {k: v for k, v in fixture["services"].items() if k != missing}}
                with patch.object(sm, "quiet", return_value=json.dumps(broken)):
                    with self.assertRaisesRegex(sm.Refusal, "INVALID_COMPOSE_MODEL"):
                        sm._external_upgrade_model(values)

    def test_external_template_rejected_before_first_write(self):
        values = {"deployment.project_name": "example", "deployment.non_interactive": True,
                  "database.mode": "external", "deployment.mode": "storage-only", "compose.file": "v1.json"}
        model = {"services": {"mega2": {"image": "mega2:1"}}}
        self.patch(patch.object(sm, "require_derived_secrets_dir", return_value=self.state))
        self.patch(patch.object(sm, "_compose_has_mega2_migrator", return_value=False))
        self.patch(patch.object(sm, "external_plan"))
        self.patch(patch.object(sm, "_verify_external_with_migrator"))
        self.patch(patch.object(sm, "quiet", return_value=json.dumps(model)))
        lock = self.patch(patch.object(sm, "_install_lock"))
        with self.assertRaisesRegex(sm.Refusal, "INVALID_COMPOSE_MODEL"):
            sm.install_external_from_state({"values": values})
        lock.assert_not_called()
        self.assertFalse(list(self.state.iterdir()))

    def test_external_data_bind_omits_root_job_and_checks_non_root_access(self):
        path = self.state.resolve()
        for explicit in (True, False):
            with self.subTest(explicit=explicit):
                app = {"image": "mega2:1", "pull_policy": "never",
                       "depends_on": {"mega2-data-migrate": {"condition": "service_completed_successfully"}}}
                base = {"services": {"mega2": app, **upgrade_jobs()}}
                if explicit:
                    sm.configure_binds(base, {"paths.mega2_data_dir": str(path)})
                else:
                    app["volumes"] = [{"type": "bind", "source": str(path), "target": "/var/lib/mega2"}]
                job = base["services"]["mega2-data-migrate"]
                job["volumes"] = [{"type": "volume", "source": "data", "target": "/var/lib/mega2"}]
                rendered = compose_gen.external_compose(base, path, {"mode": "storage-only"}, {})
                self.assertNotIn("mega2-data-migrate", rendered["services"])
                app = rendered["services"]["mega2"]
                self.assertNotIn("mega2-data-migrate", app["depends_on"])
                self.assertEqual(app["volumes"][0]["source"], str(path))
                self.assertEqual(app["environment"]["MEGA_SNOWFLAKE_REQUIRE_V2_CUTOVER"], "true")
                upgrade.engine.reset_mock()
                sm._prepare_external_data(rendered, "example", path / "compose.yml")
                upgrade.engine.assert_called_once()
                cmd = upgrade.engine.call_args[0]
                self.assertEqual(cmd[cmd.index("--user") + 1], "10001:10001")
                self.assertIn("mktemp", cmd[cmd.index("-ec") + 1])
                self.assertNotIn("chown", " ".join(cmd))
                with patch.object(upgrade, "prepare_data", side_effect=PermissionError):
                    with self.assertRaisesRegex(sm.Refusal, "VOLUME_DENIED"):
                        sm._prepare_external_data(rendered, "example", path / "compose.yml")
