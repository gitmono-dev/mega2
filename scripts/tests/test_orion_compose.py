"""Local tests. No Docker daemon or running containers required."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "orion-compose.py"
SPEC = importlib.util.spec_from_file_location("orion_compose", SCRIPT)
stack = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(stack)


class OrionCompose(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.state = self.root / "state"
        self.runtime = self.root / "runtime"
        self.args = [
            sys.executable, str(SCRIPT), "-p", "orion-config-test",
            "--state-dir", str(self.state), "--runtime-dir", str(self.runtime),
        ]
        self.env = {"PATH": os.environ["PATH"], "HOME": str(self.root),
                    "COMPOSE_DISABLE_ENV_FILE": "1"}

    def prepare(self):
        return stack.prepare(self.state, self.runtime)

    def test_recreate_runtime_preserves_identity(self):
        first = self.prepare()
        bundle = self.state / "private"
        original = {p: p.read_bytes() for p in bundle.iterdir()}
        self.assertEqual(bundle.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.runtime.stat().st_mode & 0o777, 0o700)
        Path(first["SCORPIO_WORKSPACE_DIR"]).rmdir()
        self.runtime.rmdir()
        self.assertEqual(first, self.prepare())
        self.assertTrue(all(p.read_bytes() == value for p, value in original.items()))
        self.assertTrue(Path(first["SCORPIO_WORKSPACE_DIR"]).is_dir())

    def test_missing_or_corrupt_secrets_are_not_rotated(self):
        self.prepare()
        key = self.state / "private" / "orion_signing"
        key.unlink()
        with self.assertRaises(OSError):
            self.prepare()
        self.assertFalse(key.exists())
        key.write_text("bad")
        key.chmod(0o444)
        with self.assertRaises(ValueError):
            self.prepare()

    def test_rejects_directory_aliases_and_public_permissions(self):
        for path in (self.runtime, stack.ROOT / ".state", self.runtime / "private"):
            with self.assertRaises(ValueError):
                stack.prepare(path, self.runtime)
        self.prepare()
        self.state.chmod(0o755)
        with self.assertRaises(ValueError):
            self.prepare()
        self.state.chmod(0o700)
        key = self.state / "private" / "mst2_token"
        key.unlink()
        key.symlink_to(self.state / "private" / "ci_callback")
        with self.assertRaises(ValueError):
            self.prepare()

    def test_preflight_refuses_nonshared_mount_and_remote_engine(self):
        with patch.dict(os.environ, {}, clear=True), \
                patch.object(Path, "is_char_device", return_value=True), \
                patch.object(subprocess, "check_output") as query:
            query.side_effect = ["unix:///var/run/docker.sock", "private"]
            with self.assertRaisesRegex(ValueError, "shared"):
                stack.preflight(self.runtime)
            query.side_effect = ["ssh://remote"]
            with self.assertRaisesRegex(ValueError, "local"):
                stack.preflight(self.runtime)

    def test_active_remote_context_cannot_be_masked_by_a_local_socket(self):
        with patch.dict(os.environ, {"DOCKER_HOST": "unix:///var/run/docker.sock",
                                     "DOCKER_CONTEXT": "other"}, clear=True), \
                patch.object(subprocess, "check_output", return_value="ssh://other"):
            with self.assertRaisesRegex(ValueError, "local"):
                stack.local_engine()

    def test_default_state_is_scoped_to_project(self):
        env = dict(self.env, XDG_STATE_HOME=str(self.root), XDG_RUNTIME_DIR=str(self.runtime))
        ids = set()
        for project in ("demo-a", "demo-b"):
            subprocess.check_output([sys.executable, str(SCRIPT), "-p", project,
                                     "--postgres-ipv4", "172.20.0.3/16", "init"], env=env)
            ids.add((self.root / "mega2-orion" / project / "private" / "instance").read_text())
        self.assertEqual(len(ids), 2)

    def test_database_identity_is_stable_and_never_silently_reassigned(self):
        identity = self.prepare()["MEGA2_MST2_INSTANCE_UUID"]
        with patch.object(stack, "existing_postgres", return_value="172.18.0.5/16"):
            saved = stack.postgres_network(self.state, "review", identity, None, True)
        self.assertEqual(saved["MEGA2_PG_ADDRESS"], "172.18.0.5")
        self.assertEqual(saved, stack.postgres_network(self.state, "review", identity, None, False))
        with self.assertRaises(ValueError):
            stack.postgres_network(self.state, "review", identity, "172.18.0.2/16", True)

    def test_invalid_database_addresses_do_not_poison_state(self):
        identity = self.prepare()["MEGA2_MST2_INSTANCE_UUID"]
        for spec in ("127.0.0.3/24", "100.64.0.3/24", "192.0.2.3/24", "10.0.0.1/16",
                     "10.0.0.3/30", "192.168.0.255/24"):
            with self.assertRaises(ValueError):
                stack.postgres_network(self.state, "review", identity, spec, True)
            self.assertFalse((self.state / "postgres-ipv4").exists())
        networks = stack.postgres_network(self.state, "review", identity, "10.0.0.4/8", True)
        self.assertTrue(networks["ORION_STORAGE_SUBNET"].startswith("172.30."))

    def test_preserves_only_matching_live_storage(self):
        env = {"MEGA2_PG_ADDRESS": "172.18.0.5", "MEGA2_PG_DYNAMIC": "172.18.128.0/17"}
        checks = ["pg rd fs", b'[{"Subnet":"172.18.0.0/16"}]',
                  "postgres p\nredis r\nrustfs f",
                  "postgres p pg img1 healthy 172.18.0.5\n"
                  "redis r rd img2 healthy 172.18.0.3\nrustfs f fs img3 healthy 172.18.0.2",
                  "img1", "img2", "img3"]
        with patch.object(subprocess, "check_output") as query:
            query.side_effect = checks
            self.assertTrue(stack.reuse_live_bridge("p", env, []))
            query.side_effect = ["pg rd fs", b'[{"IPRange":"172.18.128.0/17"}]']
            self.assertFalse(stack.reuse_live_bridge("p", env, []))
            query.side_effect = [""]
            self.assertFalse(stack.reuse_live_bridge("p", env, []))
            for args, index, replacement in [
                ([], 0, "pg rd"), ([], 4, "new-image"),
                ([], 3, checks[3].replace(".0.5", ".0.8")),
                ([], 2, checks[2].replace("redis r", "redis other")),
                (["--force-recreate"], 0, checks[0]), (["--pull", "always"], 0, checks[0]),
            ]:
                responses = checks.copy()
                responses[index] = replacement
                query.side_effect = responses
                with self.assertRaises(ValueError):
                    stack.reuse_live_bridge("p", env, args)

    @unittest.skipUnless(shutil.which("docker"), "docker compose is required to render YAML")
    def test_storage_init_cannot_succeed_with_a_missing_script(self):
        subprocess.check_output([*self.args, "--postgres-ipv4", "172.20.0.3/16", "init"], env=self.env)
        model = json.loads(subprocess.check_output(
            [*self.args, "config", "--format", "json"], cwd=stack.ROOT, env=self.env,
        ))
        service = model["services"]["orion-rustfs-init"]
        entry = service["entrypoint"]
        self.assertEqual(entry[:2], ["/bin/sh", "-ec"])
        self.assertEqual(entry[-1], "/opt/orion/bootstrap-storage.sh")
        mount = next(v for v in service["volumes"] if v["target"] == entry[-1])
        self.assertEqual(mount["type"], "bind")
        self.assertTrue(mount["read_only"])
        self.assertFalse(mount.get("bind", {}).get("create_host_path", False))
        # Compose may escape dollar signs again when serializing the model.
        probe = self.root / "bootstrap with spaces.sh"

        def execute():
            return subprocess.run(
                [*entry[:2], entry[2].replace("$$", "$"), entry[3], str(probe)],
                text=True, capture_output=True, env=self.env,
            )

        for kind in ("missing", "directory", "empty"):
            with self.subTest(kind=kind):
                if kind == "directory":
                    probe.mkdir()
                if kind == "empty":
                    probe.rmdir()
                    probe.touch()
                result = execute()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("bootstrap-storage.sh", result.stderr)
        probe.write_text("#!/bin/sh\nexit 17\n")
        self.assertEqual(execute().returncode, 17)
        probe.write_text("#!/bin/sh\necho ready\n")
        self.assertEqual(execute().stdout.strip(), "ready")

    def test_compile_cache_is_an_explicit_review_only_volume(self):
        overlay = "docker/compose.orion-compile.yml"
        for live in (False, True):
            for checks in (False, True):
                paths = stack.compose_files(False, checks, live, True)
                self.assertEqual(paths[-1], overlay)
                self.assertIn("docker/compose.orion.yml", paths)
                self.assertNotIn(overlay, stack.compose_files(False, checks, live))
                self.assertEqual("docker/compose.orion-checks.yml" in paths, checks)
        with self.assertRaises(ValueError):
            stack.compose_files(True, False, False, True)

    def test_compose_entry_and_live_overlays(self):
        base = ["linux-megaui-compose.yml"]
        postgres = ["docker/compose.postgres-address.yml"]
        worker = ["docker/compose.orion.yml"]
        checks = ["docker/compose.orion-checks.yml"]
        for live in (True, False):
            common = base if live else base + postgres
            self.assertEqual(stack.compose_files(True, False, live), common)
            self.assertEqual(stack.compose_files(False, True, live), common + worker + checks)
            self.assertEqual(stack.compose_files(False, False, live), common + worker)

    def test_commands_do_not_silently_generate_state(self):
        result = subprocess.run([*self.args, "config", "--quiet"], capture_output=True,
                                text=True, env=self.env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Run init first", result.stderr)
        self.assertFalse(self.state.exists())

    @unittest.skipUnless(shutil.which("docker"), "docker compose is required to render YAML")
    def test_merged_compose_model(self):
        def render(argv, **overrides):
            return json.loads(subprocess.check_output(
                [*argv, "config", "--format", "json"], cwd=stack.ROOT, env={**self.env, **overrides},
            ))

        base = render(["docker", "compose", "-p", "orion-config-test",
                       "-f", "linux-megaui-compose.yml"])
        subprocess.check_output([*self.args, "--postgres-ipv4", "172.20.0.3/16", "init"], env=self.env)
        manifest = render(self.args)
        gated = render([*self.args, "--require-checks"])
        cache_args = [*self.args, "--require-checks", "--compile-cache"]
        cached = render(cache_args, ORION_BUCK2_COMPILE_MEMORY="")
        bounded = render(cache_args, ORION_BUCK2_COMPILE_MEMORY="20g")
        self.assertEqual(int(cached["services"]["buck2"].get("mem_limit", 0)), 0)
        self.assertEqual(int(bounded["services"]["buck2"]["mem_limit"]), 20 * 2**30)
        for key, service in bounded["services"].items():
            if key != "buck2":
                self.assertEqual(service.get("mem_limit"), cached["services"][key].get("mem_limit"))
        cache_mount = "/var/cache/mega2-compile"
        agent = cached["services"]["buck2"]
        owner, group = agent["user"].split(":")
        self.assertEqual(agent["user"], gated["services"]["buck2"]["user"])
        recipe = (stack.ROOT / "docker/Dockerfile.buck2-mega2").read_text()
        self.assertIn(f"install -d -m0700 -o {owner} -g {group} {cache_mount}", recipe)
        self.assertNotIn("orion-compile", gated["volumes"])
        self.assertNotIn("ORION_BUCK2_COMPILE_NAMESPACE",
                         gated["services"]["buck2"].get("environment", {}))
        self.assertEqual(agent["environment"]["ORION_BUCK2_COMPILE_NAMESPACE"],
                         cached["services"]["mega2"]["environment"]["MEGA_MST2__INSTANCE_UUID"])
        mounts = [(name, item["target"]) for name, svc in cached["services"].items()
                  for item in svc.get("volumes", []) if item.get("source") == "orion-compile"]
        self.assertEqual(mounts, [("buck2", cache_mount)])
        services = manifest["services"]
        self.assertNotIn("scorpiofs", base["services"])
        self.assertNotIn("ORION2_BASE_URL", base["services"]["megaui-next"]["environment"])
        self.assertTrue(base["services"].keys() <= services.keys())
        for service, repo in (("mega2", "mega2"), ("megaui-next", "megaui"),
                              ("orion-server", "orion2"), ("scorpiofs", "scorpiofs"),
                              ("buck2", "orion2"), ("orion-worker", "orion2")):
            root = stack.ROOT if repo == "mega2" else stack.ROOT.parent / repo
            self.assertEqual(Path(services[service]["build"]["context"]).resolve(), root.resolve())
        retained = render([*self.args, "--base-only"])
        self.assertEqual(retained["services"].keys(), base["services"].keys())
        self.assertEqual(retained["services"]["postgres"], services["postgres"])
        self.assertEqual(services["postgres"]["networks"]["default"]["ipv4_address"], "172.20.0.3")
        self.assertEqual(manifest["networks"]["default"]["ipam"]["config"][0]["ip_range"],
                         "172.20.128.0/17")
        blocks = [stack.ipaddress.IPv4Network(network["ipam"]["config"][0]["subnet"])
                  for network in manifest["networks"].values()]
        self.assertEqual(len(blocks), 3)
        for i, block in enumerate(blocks):
            self.assertFalse(any(block.overlaps(other) for other in blocks[:i]))
        for name in ("redis", "rustfs", "rustfs-init"):
            self.assertEqual(services[name], base["services"][name])
        for name, volume in base["volumes"].items():
            self.assertEqual(manifest["volumes"][name], volume)
        for name in base["services"]:
            for field in ("volumes", "ports", "command", "depends_on"):
                self.assertEqual(services[name].get(field), base["services"][name].get(field))
        self.assertEqual(services["mega2"]["image"], services["mega2-data-migrate"]["image"])
        self.assertEqual(services["mega2"]["environment"]["MEGA_MST2__LOCAL_BUILD_RECEIPTS"], "true")
        self.assertEqual(services["mega2"]["environment"]["MEGA_OBJECT_STORAGE__STORAGE_TYPE"],
                         "s3compatible")
        self.assertNotIn("MEGA_CI_CHECKS__ENABLED", services["mega2"]["environment"])
        self.assertNotIn("ci_callback", manifest["secrets"])
        self.assertEqual(gated["services"]["mega2"]["environment"]["MEGA_CI_CHECKS__ENABLED"], "true")
        self.assertNotIn("orion-server", services["megaui-next"]["depends_on"])
        self.assertNotEqual(services["orion-postgres"]["volumes"][0]["source"],
                            services["postgres"]["volumes"][0]["source"])
        browser = services["megaui-next"]["environment"]
        worker = services["orion-worker"]["environment"]
        self.assertEqual(browser["ORION2_SCORPIO_WORKER_ID"], worker["ORION_WORKER_ID"])
        self.assertEqual(browser["ORION2_ENVIRONMENT_ID"], worker["ORION_WORKER_ENVIRONMENT_ID"])
        self.assertFalse(any(k.startswith("NEXT_PUBLIC_ORION") for k in browser))
        self.assertEqual(worker["ORION_WORKER_WORKSPACE_BACKEND"], "scorpiofs")
        self.assertEqual(worker["ORION_WORKER_EXECUTOR"], "buck2")
        self.assertNotIn("secrets", services["buck2"])
        launcher = stack.ROOT / "docker/buck2-scorpio.sh"
        self.assertTrue(launcher.is_file() and os.access(launcher, os.X_OK))
        subprocess.run(["/bin/sh", "-n", str(launcher)], check=True)
        for model in (manifest, gated):
            agent = model["services"]["buck2"]
            binary = "/usr/local/bin/buck2-scorpio"
            self.assertEqual(agent["command"][-2:], ["--buck2-bin", binary])
            mount, = [m for m in agent["volumes"] if m["target"] == binary]
            self.assertTrue(mount["read_only"])
            self.assertEqual(mount["source"], str(launcher))
            self.assertFalse(mount["bind"].get("create_host_path", False))
        self.assertNotEqual(services["buck2"].get("network_mode"), "host")
        self.assertEqual(services["orion-worker"]["build"]["target"], "runtime")
        self.assertEqual(worker["ORION_WORKER_JWT_TTL_SECS"], "300")
        with patch.dict(self.env, ORION_WORKER_TARGET="scorpio-runtime",
                        ORION_WORKER_JWT_TTL_SECS="900"):
            slim = render(self.args)
        self.assertEqual(slim["services"]["orion-worker"]["environment"]
                         ["ORION_WORKER_JWT_TTL_SECS"], "900")
        self.assertEqual(slim["services"]["orion-worker"]["build"]["target"], "scorpio-runtime")
        self.assertEqual(services["buck2"]["volumes"], gated["services"]["buck2"]["volumes"])
        self.assertNotIn("ci_callback", {s["source"] for s in services["mega2"]["secrets"]})
        for name in ("mega2", "orion-server"):
            self.assertIn("ci_callback", {s["source"] for s in gated["services"][name]["secrets"]})
        for name, service in services.items():
            self.assertFalse(service.get("privileged", False))
            self.assertEqual(bool(service.get("devices")), name == "scorpiofs")
            self.assertEqual("SYS_ADMIN" in service.get("cap_add", []), name == "scorpiofs")
            for port in service.get("ports", []):
                self.assertEqual(port["host_ip"], "127.0.0.1")
        for service in ("scorpiofs", "buck2", "orion-worker"):
            mount, = [m for m in services[service]["volumes"]
                      if m["target"] == "/var/lib/scorpiofs/store/workspaces-v3"]
            self.assertEqual(mount["source"], self.prepare()["SCORPIO_WORKSPACE_DIR"])
            self.assertEqual(mount["bind"]["propagation"],
                             "rshared" if service == "scorpiofs" else "rslave")
        rendered = json.dumps([manifest, gated, cached])
        for name in stack.FILES:
            self.assertFalse((self.state / "private" / name).read_text() in rendered,
                             "credential value appeared in the rendered project")


if __name__ == "__main__":
    unittest.main()
