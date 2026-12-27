import ast
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = Path(__file__).resolve().parents[1]
PY_DIR = SCRIPTS / "deploy_local/py"
sys.path.insert(0, str(PY_DIR))
import test_disposable as disp
import test_runner as runner
sys.path.insert(0, str(SCRIPTS))
from deploy_local.py import app
from deploy_local.py import compose_gen
sys.path.pop(0)

PRODUCTION = {
    "database_host": "10.42.0.7",
    "database_url": "postgres://mega2:pw@10.42.0.7:5432/mega2",
    "object_host": "objects.production.example",
    "object_url": "http://objects.production.example:9000",
    "targets": {"core": "http://10.42.0.7:8000"},
    "ports": {"web": 7001},
    "external_database_url": "postgres://mega2:pw@10.42.0.7:5432/ext",
    "public_url": "https://custom.public.example",
    "mode": "megaui",
}


class DisposableTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="dltest-disp-"))
        os.chmod(self.root, 0o700)
        self.sentinel = self.root / "production.sentinel"
        self.sentinel.write_text("PRODUCTION\n", encoding="utf-8")
        self.log = self.root / "compose.ndjson"
        self.previous = {
            "runner": disp.COMPOSE_RUNNER,
            "http": disp.HTTP_GET,
            "fetch": disp.HTTP_FETCH,
            "schema": disp.SCHEMA_ROWS,
            "review": disp.REVIEW_OP,
            "oci": disp.OCI_PROBE,
            "residue": disp.RESIDUE_SCAN,
        }
        self.calls = []

        def recorder(argv, cwd=None, env=None, timeout=60):
            self.calls.append(list(argv))
            with self.log.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({"argv": list(argv)}) + "\n")
            return {"rc": 0, "stdout": "0" if "psql" in argv else "", "stderr": ""}

        disp.COMPOSE_RUNNER = recorder
        disp.HTTP_GET = lambda url: 200
        disp.HTTP_FETCH = lambda method, url, body: (200, b'{"ok":true}')
        disp.SCHEMA_ROWS = None
        disp.REVIEW_OP = lambda kind, run: {"kind": kind, "observed": True}
        disp.OCI_PROBE = lambda run: {"registry": True}
        disp.RESIDUE_SCAN = lambda run: []
        self.previous_disposable_root = os.environ.get("DL_DISPOSABLE_ROOT")
        os.environ["DL_DISPOSABLE_ROOT"] = str(self.root / "parent")

    def tearDown(self):
        disp.COMPOSE_RUNNER = self.previous["runner"]
        disp.HTTP_GET = self.previous["http"]
        disp.HTTP_FETCH = self.previous["fetch"]
        disp.SCHEMA_ROWS = self.previous["schema"]
        disp.REVIEW_OP = self.previous["review"]
        disp.OCI_PROBE = self.previous["oci"]
        disp.RESIDUE_SCAN = self.previous["residue"]
        if self.previous_disposable_root is None:
            os.environ.pop("DL_DISPOSABLE_ROOT", None)
        else:
            os.environ["DL_DISPOSABLE_ROOT"] = self.previous_disposable_root
        shutil.rmtree(self.root, ignore_errors=True)

    def plan(self, mode="megaui", features=None):
        production = dict(PRODUCTION)
        production["sentinel_path"] = str(self.sentinel)
        production["mode"] = mode
        return runner.plan_from_config({
            "mode": mode,
            "features": features or {"oci": True, "traces": True},
            "targets": {"core": "http://127.0.0.1:9"},
            "project": "project",
            "production": production,
            "database": {"external_mega2_url": PRODUCTION["external_database_url"]},
            "public_url": PRODUCTION["public_url"],
            "ports": {"postgres": 15433, "mega2_http": 9000},
        })

    def test_dl18_pre_unlock_cli_is_unknown_and_adapter_dry_run_creates_nothing(self):
        stderr = io.StringIO()
        rc = app.cli_main(["test", "--mode", "read-only"], stdout=io.StringIO(), stderr=stderr,
                          environ={}, stage=17, unlocked=())
        self.assertNotEqual(rc, 0)
        self.assertEqual(json.loads(stderr.getvalue())["error"]["code"], "UNKNOWN_SUBCOMMAND")
        self.assertIsNone(app.evaluate_gate(["test", "--mode", "full-disposable"], stage=17, unlocked=()))
        before = set(Path(os.environ["DL_DISPOSABLE_ROOT"]).glob("*")) if Path(os.environ["DL_DISPOSABLE_ROOT"]).exists() else set()
        out = io.StringIO()
        code = runner.main(
            ["--mode=full-disposable", "--dry-run", "--json"],
            stdin=io.StringIO("{}"), stdout=out, environ={"DL_DISPOSABLE_ADAPTER": "1"},
        )
        self.assertEqual(code, 0, out.getvalue())
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["mode"], "full-disposable")
        self.assertTrue(payload["dryRun"])
        after = set(Path(os.environ["DL_DISPOSABLE_ROOT"]).glob("*")) if Path(os.environ["DL_DISPOSABLE_ROOT"]).exists() else set()
        self.assertEqual(before, after)
        self.assertEqual(self.calls, [])

    def test_dl18_cleanup_never_deletes_an_unallocated_parent(self):
        parent = Path(os.environ["DL_DISPOSABLE_ROOT"])
        parent.mkdir(parents=True)
        marker = parent / "keep-me"
        marker.write_text("stay\n", encoding="utf-8")
        plan = self.plan()
        plan["production"]["database_url"] = "://bad"
        with self.assertRaises(disp.DisposableError) as caught:
            disp.start_stack(plan)
        self.assertEqual(caught.exception.code, "PRODUCTION_INVENTORY_UNRESOLVED")
        self.assertTrue(marker.is_file())
        self.assertEqual(self.calls, [])

    def test_dl18_failed_up_still_runs_down_and_keeps_compose_on_down_failure(self):
        def recorder(argv, cwd=None, env=None, timeout=60):
            self.calls.append(list(argv))
            if "up" in argv:
                return {"rc": 1, "stdout": "", "stderr": "up failed"}
            if "down" in argv:
                return {"rc": 1, "stdout": "", "stderr": "down failed"}
            return {"rc": 0, "stdout": "", "stderr": ""}

        disp.COMPOSE_RUNNER = recorder
        with self.assertRaises(disp.DisposableError):
            disp.start_stack(self.plan())
        self.assertTrue(any("up" in call for call in self.calls))
        self.assertTrue(any("down" in call for call in self.calls))
        leftovers = list(Path(os.environ["DL_DISPOSABLE_ROOT"]).glob("dltest-*/compose.json"))
        self.assertTrue(leftovers)

    def test_dl18_signal_during_cleanup_does_not_reenter(self):
        run = disp.start_stack(self.plan())
        entered = {"n": 0}

        def recorder(argv, cwd=None, env=None, timeout=60):
            self.calls.append(list(argv))
            if "down" in argv:
                entered["n"] += 1
                nested = run.cleanup()
                self.assertTrue(nested.get("deferred"))
            return {"rc": 0, "stdout": "", "stderr": ""}

        disp.COMPOSE_RUNNER = recorder
        report = run.cleanup()
        self.assertTrue(report["cleaned"])
        self.assertEqual(entered["n"], 1)
        self.assertFalse(Path(run.root).exists())

    def test_dl18_production_is_compared_after_destroy(self):
        def recorder(argv, cwd=None, env=None, timeout=60):
            self.calls.append(list(argv))
            if "down" in argv:
                self.sentinel.write_text("POLLUTED\n", encoding="utf-8")
            return {"rc": 0, "stdout": "", "stderr": ""}

        disp.COMPOSE_RUNNER = recorder
        summary = disp.execute(self.plan())
        rows = {row["case"]: row for row in summary["cases"]}
        self.assertEqual(rows["disposable.production_unchanged"]["status"], "fail")
        self.assertEqual(summary["status"], "fail")
        self.assertEqual(self.sentinel.read_text(encoding="utf-8"), "POLLUTED\n")

    def test_dl18_inventory_sees_external_port_and_plan_database_url(self):
        env_path = self.root / ".env"
        env_path.write_text("MEGA_DATABASE__EXTERNAL_PORT=45678\n", encoding="utf-8")
        plan = self.plan()
        plan["production"]["env_path"] = str(env_path)
        inventory = disp.resolve_production_inventory(plan)
        ports = {item["port"] for item in inventory["published"]}
        self.assertIn(45678, ports)
        self.assertIn(5432, ports)
        rendered, model, stand_ins, inventory = disp.render_stack(plan, "dltest-abc123", plan["production"])
        self.assertIn("MEGA_DATABASE__DB_URL", rendered)
        self.assertIn("MEGA_REDIS__URL", rendered)
        self.assertIn("MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID", rendered)
        self.assertIn("MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY", rendered)
        self.assertIn("rustfs-init", rendered)
        self.assertNotIn("10.42.0.7", rendered)
        self.assertEqual(model["services"]["mega2"]["command"], ["service", "http", "--host", "0.0.0.0", "-p", "8000"])
        services = model["services"]
        self.assertEqual(services["mega2"]["ports"], [f"127.0.0.1:{stand_ins['ports']['mega2']}:8000"])
        self.assertEqual(services["mega2"]["image"], "genedna/mega2:latest")
        self.assertEqual(services["megaui-next"]["image"], "genedna/megaui:latest")
        env = services["mega2"]["environment"]
        self.assertEqual(env["MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"], "http://rustfs:9000")
        self.assertEqual(env["MEGA_DATABASE__HOST"], "postgres")
        self.assertIn("@redis:6379/", env["MEGA_REDIS__URL"])
        for service in services.values():
            self.assertEqual(service["networks"], ["dltest-abc123-net"])

    def test_dl18_review_and_oci_cases_require_observed_operations(self):
        summary = disp.execute(self.plan())
        self.assertEqual(summary["status"], "pass", summary)
        names = {row["case"] for row in summary["cases"] if row["status"] == "pass"}
        self.assertIn("review.change_list", names)
        self.assertIn("disposable.oci", names)
        storage = disp.execute(self.plan(mode="storage-only"))
        skipped = {row["case"] for row in storage["cases"] if row["status"] == "skip"}
        self.assertIn("review.change_list", skipped)
        disp.REVIEW_OP = None
        disp.HTTP_FETCH = lambda method, url, body: (500, b"no")
        disp.HTTP_GET = lambda url: 200
        failed = disp.execute(self.plan())
        self.assertEqual(failed["status"], "fail")
        review_rows = [row for row in failed["cases"] if row["case"].startswith("review.")]
        self.assertTrue(review_rows)
        self.assertTrue(all(row["status"] == "fail" for row in review_rows))

    def test_dl18_docker_config_rolls_back_when_entry_fails(self):
        previous = os.environ.get("DOCKER_CONFIG")
        cfg = disp.DockerConfig("dltest")
        original = Path.write_text

        def boom(self, *args, **kwargs):
            raise OSError("config write failed")

        Path.write_text = boom
        try:
            with self.assertRaises(OSError):
                cfg.__enter__()
        finally:
            Path.write_text = original
        self.assertEqual(os.environ.get("DOCKER_CONFIG"), previous)
        self.assertTrue(cfg.path is None or not Path(cfg.path).exists())

    def test_dl18_stub_env_cannot_pass_production(self):
        previous = disp.COMPOSE_RUNNER
        disp.COMPOSE_RUNNER = None
        os.environ["DL_DISPOSABLE_COMPOSE_STUB"] = "1"
        try:
            with self.assertRaises(disp.DisposableError) as caught:
                disp.start_stack(self.plan())
            self.assertEqual(caught.exception.code, "DISPOSABLE_STUB_REFUSED")
        finally:
            os.environ.pop("DL_DISPOSABLE_COMPOSE_STUB", None)
            disp.COMPOSE_RUNNER = previous

    def test_dl18_successful_run_leaves_no_workdir(self):
        summary = disp.execute(self.plan())
        self.assertEqual(summary["status"], "pass", summary)
        parent = Path(os.environ["DL_DISPOSABLE_ROOT"])
        self.assertEqual(list(parent.glob("dltest-*")), [])
        self.assertEqual(self.sentinel.read_text(encoding="utf-8"), "PRODUCTION\n")

    def test_dl18_adapter_and_installer_are_wired(self):
        source = (ROOT / "scripts/deploy_local/sh_40_ops.sh").read_text(encoding="utf-8")
        self.assertIn("dl_test_disposable()", source)
        self.assertIn("DL_DISPOSABLE_ADAPTER=1", source)
        installer = (ROOT / "deploy-local.sh").read_text(encoding="utf-8")
        self.assertIn("dl_test_disposable()", installer)
        self.assertIn("disposable_compose", installer)
        self.assertNotIn("DISPOSABLE_ADAPTER_ENTRY", (ROOT / "scripts/deploy_local/py/app.py").read_text(encoding="utf-8"))
        proc = subprocess.run(
            ["bash", "-c", 'source "$1"; dl_test_disposable --dry-run --json', "dl18",
             str(ROOT / "scripts/deploy_local/sh_40_ops.sh")],
            capture_output=True, text=True, timeout=30, cwd=str(ROOT),
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["mode"], "full-disposable")

    def test_dl18_schema_defaults_do_not_hide_an_empty_inventory(self):
        with self.assertRaises(disp.DisposableError) as caught:
            disp.resolve_production_inventory({"mode": "megaui"})
        self.assertEqual(caught.exception.code, "PRODUCTION_INVENTORY_UNRESOLVED")

    def test_dl18_port_collision_is_rejected(self):
        original = disp.allocate_port

        def collide(reserved):
            return 15433

        disp.allocate_port = collide
        try:
            with self.assertRaises(disp.DisposableError) as caught:
                disp.start_stack(self.plan())
            self.assertEqual(caught.exception.code, "PRODUCTION_PORT_COLLISION")
        finally:
            disp.allocate_port = original
        self.assertEqual(self.calls, [])

    def test_dl18_residue_and_external_row_fail_the_run(self):
        row = self.root / "external.row"
        row.write_text("ROW\n", encoding="utf-8")
        plan = self.plan()
        plan["production"]["external_row_path"] = str(row)

        def recorder(argv, cwd=None, env=None, timeout=60):
            self.calls.append(list(argv))
            if "down" in argv:
                row.write_text("CHANGED\n", encoding="utf-8")
            return {"rc": 0, "stdout": "", "stderr": ""}

        disp.COMPOSE_RUNNER = recorder
        summary = disp.execute(plan)
        rows = {item["case"]: item for item in summary["cases"]}
        self.assertEqual(rows["disposable.production_unchanged"]["status"], "fail")
        self.assertEqual(row.read_text(encoding="utf-8"), "CHANGED\n")
        disp.RESIDUE_SCAN = lambda run: ["volume"]
        dirty = disp.execute(self.plan())
        dirty_rows = {item["case"]: item for item in dirty["cases"]}
        self.assertEqual(dirty_rows["disposable.zero_residue"]["status"], "fail")
        self.assertEqual(dirty["status"], "fail")

    def test_dl18_interrupt_after_private_mkdir(self):
        parent = Path(os.environ["DL_DISPOSABLE_ROOT"])
        mkdir = Path.mkdir

        def interrupt(path, *args, **kwargs):
            mkdir(path, *args, **kwargs)
            if path.parent == parent and path.name.startswith("dltest-"):
                os.kill(os.getpid(), signal.SIGINT)

        with mock.patch.object(Path, "mkdir", interrupt), self.assertRaises(SystemExit) as caught:
            disp.execute(self.plan())
        self.assertEqual(caught.exception.code, 128 + signal.SIGINT)
        self.assertEqual(list(parent.glob("dltest-*")), [])
        self.assertFalse(self.calls)

    def test_dl18_snapshot_failure_after_private_mkdir(self):
        parent = Path(os.environ["DL_DISPOSABLE_ROOT"])
        with mock.patch.object(disp, "production_snapshot", side_effect=[{}, OSError("snapshot")]):
            with self.assertRaisesRegex(OSError, "snapshot"):
                disp.execute(self.plan())
        self.assertEqual(list(parent.glob("dltest-*")), [])
        self.assertFalse(self.calls)

    def test_dl18_cold_start_and_migrated_schema(self):
        disp.HTTP_GET = mock.Mock(side_effect=[ConnectionResetError(), 200])
        run = disp.start_stack(self.plan())
        try:
            self.assertEqual(disp.HTTP_GET.call_count, 2)
            deps = run.model["services"]["mega2"]["depends_on"]
            for service in ("postgres", "redis", "rustfs-init"):
                self.assertEqual(deps[service]["condition"], "service_healthy")
                self.assertIn("healthcheck", run.model["services"][service])
            self.assertIn("--wait", self.calls[0])
            self.assertEqual(self.calls[0][-1], "postgres")
            self.assertIn("pg_catalog.pg_tables", self.calls[1][-1])
            self.assertEqual(self.calls[2][-2:], ["up", "-d"])
            disp._case_blank_schema({}, {"run": run})
            for table in ("seaql_migrations", "queue_control", "git_repo", "access_token", "ssh_keys"):
                self.assertIn("public." + table, self.calls[3][-1])
            for invalid in ("", "1"):
                with mock.patch.object(disp, "COMPOSE_RUNNER", return_value={"rc": 0, "stdout": invalid}):
                    with self.assertRaises(disp.DisposableError):
                        disp._case_blank_schema({}, {"run": run})
        finally:
            run.cleanup()

    def test_dl18_nonblank_prevents_application_start_and_reset_is_mapped(self):
        disp.SCHEMA_ROWS = lambda run: 1
        with self.assertRaises(disp.DisposableError):
            disp.start_stack(self.plan())
        self.assertEqual(len([call for call in self.calls if "up" in call]), 1)
        self.assertTrue(any("down" in call for call in self.calls))
        disp.HTTP_FETCH = mock.Mock(side_effect=ConnectionResetError())
        with self.assertRaises(disp.DisposableError):
            disp._http_fetch("GET", "http://localhost/", None)

    def test_dl18_signal_during_up_still_runs_down(self):
        def recorder(argv, cwd=None, env=None, timeout=60):
            self.calls.append(list(argv))
            if "up" in argv:
                os.kill(os.getpid(), signal.SIGTERM)
            return {"rc": 0, "stdout": "", "stderr": ""}

        disp.COMPOSE_RUNNER = recorder
        with self.assertRaises(SystemExit) as caught:
            disp.execute(self.plan())
        self.assertEqual(caught.exception.code, 128 + signal.SIGTERM)
        self.assertTrue(any("down" in call for call in self.calls))
        parent = Path(os.environ["DL_DISPOSABLE_ROOT"])
        self.assertEqual(list(parent.glob("dltest-*")), [])

    def test_dl18_zero_skip_guard(self):
        tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
        empty = []
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, ast.FunctionDef) and item.name.startswith("test_"):
                        if not any(isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)
                                   and child.func.attr.startswith("assert") for child in ast.walk(item)):
                            empty.append(item.name)
        self.assertEqual(empty, [])
        self.assertGreaterEqual(len([name for name in dir(self) if name.startswith("test_dl18_")]), 10)


if __name__ == "__main__":
    unittest.main()
