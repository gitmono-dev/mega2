import ast
import io
import json
import os
import stat
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
import sys

ROOT = Path(__file__).resolve().parents[2]
_SAFE_TMP = "/private/tmp" if os.path.isdir("/private/tmp") else os.path.realpath(tempfile.gettempdir())
sys.path.insert(0, str(ROOT / "scripts" / "deploy_local" / "py"))
import test_readonly as ro
import test_runner as runner
import manifest
sys.path.insert(0, str(ROOT / "scripts"))
from deploy_local.py import app
sys.path.insert(0, str(ROOT / "scripts" / "tests"))
from test_postdeploy_readonly import FakeServer


def make_plan(features=None, project="project"):
    return runner.plan_from_config({
        "mode": "megaui",
        "access": "local",
        "features": features or {"traces": False},
        "targets": {"core": "http://127.0.0.1:9000"},
        "project": project,
    })


def seed_manifest(root, project="project", deployment_id="dep-postdeploy", generation=0):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    document = manifest.new_manifest(deployment_id, project, str(root), generation=generation)
    return manifest.sync_manifest_durable(manifest.manifest_path(root), document)


def isolated_env(**extra):
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["TMPDIR"] = extra.pop("TMPDIR", env.get("TMPDIR") or _SAFE_TMP)
    env.update(extra)
    return env


class HttpOnlyServer:
    """Transport without a snapshot attribute, so the runner must attach one."""

    def __init__(self, inner=None):
        self.inner = inner or FakeServer()
        self.requests = self.inner.requests

    def __call__(self, method, url, headers, body):
        return self.inner(method, url, headers, body)


class WrappedServer:
    """Transport wrapper. Assigning FakeServer.__call__ does not change instance calls."""

    def __init__(self, inner, transform=None, on_request=None):
        self.inner = inner
        self.transform = transform
        self.on_request = on_request
        self.requests = inner.requests

    def snapshot(self):
        return self.inner.snapshot()

    def __call__(self, method, url, headers, body):
        if self.on_request is not None:
            self.on_request(method, url, headers, body)
        response = self.inner(method, url, headers, body)
        if self.transform is not None:
            return self.transform(method, url, headers, body, response)
        return response


def source_bundle_script(body):
    bundle = ROOT / "deploy-local.sh"
    return 'source "' + str(bundle) + '" </dev/null\n' + body


class PostDeployHookTests(unittest.TestCase):
    def test_dl56_deploy_runs_readonly_post_test_by_default(self):
        server = FakeServer()
        result = runner.post_deploy(make_plan(), transport=server, env={})
        self.assertEqual(result["status"], "pass")
        self.assertEqual(result["runs"], 1)
        self.assertEqual(result["summary"]["mode"], "read-only")
        self.assertTrue(server.requests)
        for method, _url, _headers, _body in server.requests:
            self.assertIn(method, ro.READ_ONLY_METHODS)

    def test_dl56_failure_returns_nonzero_and_keeps_stack(self):
        inner = FakeServer()

        def unhealthy(method, url, headers, body, response):
            if url.endswith("/api/v1/status"):
                return {"status": 503, "body": b"{}"}
            return response

        server = WrappedServer(inner, transform=unhealthy)
        result = runner.post_deploy(make_plan(), transport=server, env={})
        self.assertEqual(result["status"], "fail")
        self.assertEqual(result["runs"], 1)
        self.assertEqual(runner.post_deploy_exit(result), 1)
        source = (ROOT / "scripts/deploy_local/sh_40_ops.sh").read_text(encoding="utf-8")
        hook = source.split("dl_run_post_deploy_after_health()", 1)[1].split("dl_install_post_deploy_summary_hook()", 1)[0]
        for token in ("docker ", "volume", " down", " stop", " kill", " restart", " rm "):
            self.assertNotIn(token, hook)
        for method, _url, _headers, _body in server.requests:
            self.assertIn(method, ro.READ_ONLY_METHODS)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "authority"
            seed_manifest(root)
            spy = Path(tmp) / "docker-calls"
            bindir = Path(tmp) / "bin"
            bindir.mkdir()
            docker = bindir / "docker"
            docker.write_text("#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"" + str(spy) + "\"\nexit 0\n", encoding="utf-8")
            docker.chmod(0o755)
            ran = subprocess.run(
                ["bash", "-c", source_bundle_script("dl_run_post_deploy_after_health"), "_"],
                capture_output=True, text=True,
                env=isolated_env(
                    PATH=str(bindir) + os.pathsep + os.environ.get("PATH", ""),
                    HOME=tmp,
                    MEGA2_DEPLOY_DIR=str(Path(tmp) / "deploy"),
                    AUTHORITY_ROOT=str(root),
                    PROJECT="project",
                    MEGA2_POST_DEPLOY_TEST="on",
                    TMPDIR=tmp,
                ),
            )
            self.assertNotEqual(ran.returncode, 0, ran.stderr + ran.stdout)
            calls = spy.read_text(encoding="utf-8") if spy.exists() else ""
            for token in ("stop", " rm ", "pull", "tag", " up ", " down", "volume", "kill", "restart"):
                self.assertNotIn(token, calls)

    def test_dl56_skip_flag_and_env_off_do_no_runs(self):
        calls = []

        def transport(*args):
            calls.append(args)
            raise AssertionError("no request may be issued when the hook is disabled")

        skipped = runner.post_deploy(make_plan(), skip_flag=True, transport=transport, env={})
        disabled = runner.post_deploy(make_plan(), transport=transport, env={runner.POST_TEST_ENV: "off"})
        self.assertEqual(skipped["status"], "off")
        self.assertEqual(disabled["status"], "off")
        self.assertEqual(skipped["runs"] + disabled["runs"], 0)
        self.assertEqual(calls, [])
        self.assertEqual(runner.post_deploy_exit(skipped) + runner.post_deploy_exit(disabled), 0)
        with tempfile.TemporaryDirectory() as root:
            seed_manifest(root)
            persisted = runner.post_deploy(
                make_plan(), skip_flag=True, transport=transport, env={}, state_dir=root, run_id="dltest-off",
            )
            self.assertEqual(persisted["status"], "off")
            document = manifest.load_manifest(persisted["manifest"])
            self.assertEqual(document["tests"]["status"], "skipped")
            self.assertEqual(document["schema_version"], 1)
            self.assertEqual(document["project"], "project")

    def test_dl56_shell_adapter_honours_both_switches(self):
        script = ROOT / "scripts" / "deploy_local" / "sh_40_ops.sh"
        probe = (
            "source \"$1\"\n"
            "if dl_post_deploy_enabled; then echo enabled; else echo disabled; fi\n"
            "if dl_post_deploy_enabled --skip-post-test; then echo enabled-flag; else echo disabled-flag; fi\n"
        )
        enabled = subprocess.run(
            ["bash", "-c", probe, "_", str(script)], capture_output=True, text=True,
            env=isolated_env(MEGA2_POST_DEPLOY_TEST="on"),
        )
        self.assertEqual(enabled.stdout.split(), ["enabled", "disabled-flag"])
        disabled = subprocess.run(
            ["bash", "-c", probe, "_", str(script)], capture_output=True, text=True,
            env=isolated_env(MEGA2_POST_DEPLOY_TEST="off"),
        )
        self.assertEqual(disabled.stdout.split(), ["disabled", "disabled-flag"])

    def test_dl56_events_are_ndjson_v1(self):
        published = []
        original = runner.run_mode

        def watched(plan, mode, **kwargs):
            on_result = kwargs.get("on_result")

            def tracking(item):
                published.append(item.case)
                if on_result is not None:
                    on_result(item)

            kwargs["on_result"] = tracking
            return original(plan, mode, **kwargs)

        runner.run_mode = watched
        try:
            with tempfile.TemporaryDirectory() as tmp:
                events_path = Path(tmp) / "events.ndjson"
                bus = runner.open_event_bus(events_path=str(events_path), stdout=io.StringIO())
                try:
                    result = runner.post_deploy(
                        make_plan(), transport=FakeServer(), env={}, run_id="dltest-events", bus=bus,
                    )
                finally:
                    bus.close()
                records = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines() if line]
        finally:
            runner.run_mode = original
        self.assertEqual(result["status"], "pass")
        self.assertTrue(records)
        for record in records:
            self.assertEqual(record["schema_version"], 1)
            self.assertEqual(record["phase"], "post-deploy")
            self.assertTrue(record["message"])
        kinds = [record["event"] for record in records]
        self.assertEqual(kinds[-1], "test.summary")
        self.assertEqual(kinds.count("test.result"), len(kinds) - 1)
        self.assertEqual(published[0], records[0]["case"])
        by_case = {record["case"]: record for record in records if record["event"] == "test.result"}
        self.assertEqual(by_case["traces.capabilities"]["status"], "skip")
        self.assertEqual(by_case["http.health"]["status"], "pass")

    def test_dl56_result_is_published_before_the_next_probe(self):
        seen = []
        bus = runner.open_event_bus(stdout=io.StringIO())

        def tracking(method, url, headers, body):
            seen.append(len(bus.records))

        server = WrappedServer(FakeServer(), on_request=tracking)
        try:
            result = runner.post_deploy(make_plan(), transport=server, env={}, bus=bus)
        finally:
            bus.close()
        self.assertEqual(result["status"], "pass")
        self.assertGreaterEqual(len(seen), 2)
        self.assertGreater(seen[1], seen[0])

    def test_dl56_manifest_summary_written_durably(self):
        with tempfile.TemporaryDirectory() as root:
            seed_manifest(root)
            result = runner.post_deploy(
                make_plan(), transport=FakeServer(), env={}, state_dir=root,
                run_id="dltest-manifest", at="2026-12-17T00:00:00Z",
            )
            path = Path(result["manifest"])
            self.assertEqual(path.name, "deployment-manifest.json")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            document = manifest.load_manifest(path)
            self.assertEqual(document["tests"]["run_id"], "dltest-manifest")
            self.assertEqual(document["tests"]["status"], "pass")
            self.assertEqual(document["schema_version"], 1)
            self.assertFalse(manifest.pending_sync(path))

    def test_dl56_manifest_records_skipped_status(self):
        with tempfile.TemporaryDirectory() as root:
            seed_manifest(root)
            runner.post_deploy(
                make_plan({"traces": False}), transport=FakeServer(), env={}, state_dir=root, run_id="dltest-skip",
            )
            document = manifest.load_manifest(manifest.manifest_path(root))
            self.assertIn({"case": "traces.capabilities", "reason": "traces-disabled"}, document["tests"]["skipped"])
            enabled = make_plan({"traces": True})
            updated = manifest.record_test_result(
                document, runner.run_mode(enabled, "read-only", transport=FakeServer()),
                run_id="dltest-second", mode="read-only",
            )
            self.assertEqual(
                [entry for entry in updated["tests"]["skipped"] if entry["reason"] == "traces-disabled"],
                [],
            )
            self.assertEqual(len(updated["tests"]["history"]), 2)

    def test_dl56_missing_manifest_is_not_created(self):
        with tempfile.TemporaryDirectory() as root:
            result = runner.post_deploy(
                make_plan(), transport=FakeServer(), env={"MEGA2_POST_DEPLOY_TEST": "off"},
                state_dir=root, run_id="dltest-missing",
            )
            self.assertEqual(result["status"], "fail")
            self.assertEqual(result["writeback"], "MANIFEST_MISSING")
            self.assertEqual(result["runs"], 0)
            self.assertFalse(manifest.manifest_path(root).exists())

    def test_dl56_identity_mismatch_refuses_before_probes(self):
        calls = []

        def transport(*args):
            calls.append(args)
            raise AssertionError("identity refusal must happen before probes")

        with tempfile.TemporaryDirectory() as root:
            seed_manifest(root, project="mega2", deployment_id="dep-other")
            result = runner.post_deploy(
                make_plan(project="project"), transport=transport, env={}, state_dir=root, run_id="dltest-mismatch",
            )
            self.assertEqual(result["status"], "fail")
            self.assertEqual(result["writeback"], "MANIFEST_IDENTITY")
            self.assertEqual(calls, [])
            document = manifest.load_manifest(manifest.manifest_path(root))
            self.assertEqual(document["project"], "mega2")
            self.assertNotIn("tests", document)

    def test_dl56_generation_change_is_refused_under_authority(self):
        with tempfile.TemporaryDirectory() as root:
            seed_manifest(root, generation=1)
            identity = manifest.bind_postdeploy_identity(root, project="project")
            self.assertEqual(identity, ("project", "dep-postdeploy", 1))
            document = manifest.load_manifest(manifest.manifest_path(root))
            document["generation"] = 2
            manifest.sync_manifest_durable(manifest.manifest_path(root), document)
            with self.assertRaises(manifest.ManifestError) as raised:
                manifest.write_postdeploy_result(
                    root,
                    {"status": "pass", "counts": {"pass": 1, "fail": 0, "skipped": 0}, "skipped": []},
                    run_id="dltest-generation",
                    mode="read-only",
                    expected_identity=identity,
                )
            self.assertEqual(raised.exception.code, "MANIFEST_IDENTITY")

    def test_dl56_manifest_sync_failure_surfaces_and_keeps_marker(self):
        with tempfile.TemporaryDirectory() as root:
            seed_manifest(root)
            path = manifest.manifest_path(root)

            def failing(directory):
                # Let the pre-replace intent reach disk before failing the manifest sync.
                if (manifest.load_manifest(path).get("tests") or {}).get("run_id") == "dltest-sync":
                    raise OSError("parent directory sync failed")
                manifest.fsync_dir(directory)

            with self.assertRaises(manifest.AuthorityError) as raised:
                manifest.write_postdeploy_result(
                    root,
                    {"status": "pass", "counts": {"pass": 1, "fail": 0, "skipped": 0}, "skipped": []},
                    run_id="dltest-sync",
                    mode="read-only",
                    fsync_parent=failing,
                )
            self.assertEqual(raised.exception.code, "MANIFEST_DIR_SYNC_PENDING")
            self.assertTrue(manifest.pending_sync(path))
            document = manifest.load_manifest(path)
            self.assertEqual(document["tests"]["run_id"], "dltest-sync")

    def test_dl56_replace_failure_is_not_reported_as_pending(self):
        with tempfile.TemporaryDirectory() as root:
            seed_manifest(root)
            path = manifest.manifest_path(root)
            before = path.read_bytes()
            real_replace = os.replace

            def boom(src, dst):
                raise OSError("replace failed")

            os.replace = boom
            try:
                with self.assertRaises(OSError):
                    manifest.write_postdeploy_result(
                        root,
                        {"status": "pass", "counts": {"pass": 1, "fail": 0, "skipped": 0}, "skipped": []},
                        run_id="dltest-replace",
                        mode="read-only",
                    )
            finally:
                os.replace = real_replace
            self.assertFalse(manifest.pending_sync(path))
            self.assertEqual(path.read_bytes(), before)

    def test_dl56_concurrent_writeback_keeps_both_summaries(self):
        with tempfile.TemporaryDirectory() as root:
            seed_manifest(root)
            errors = []

            def writer(run_id):
                try:
                    manifest.write_postdeploy_result(
                        root,
                        {"status": "pass", "counts": {"pass": 1, "fail": 0, "skipped": 0}, "skipped": []},
                        run_id=run_id,
                        mode="read-only",
                    )
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)

            threads = [threading.Thread(target=writer, args=("dltest-a",)), threading.Thread(target=writer, args=("dltest-b",))]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(errors, [])
            document = manifest.load_manifest(manifest.manifest_path(root))
            run_ids = {entry["run_id"] for entry in document["tests"]["history"]}
            self.assertEqual(run_ids, {"dltest-a", "dltest-b"})

    def test_dl56_manifest_rejects_plaintext_credentials(self):
        with self.assertRaises(manifest.ManifestError) as raised:
            manifest.reject_secrets({"deploy": {"admin_password": "secret-value"}})
        self.assertEqual(raised.exception.code, "MANIFEST_SECRET")
        self.assertTrue(manifest.reject_secrets({"deploy": {"admin": "mega2", "tls": {"mode": "custom"}}}))

    def test_dl56_post_deploy_cli_exit_code(self):
        out = io.StringIO()
        code = runner.main(["--post-deploy", "--json", "--skip-post-test"], stdout=out)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["status"], "off")
        out = io.StringIO()
        code = runner.main(
            ["--post-deploy", "--json"],
            stdout=out,
            transport_factory=lambda plan: FakeServer(),
        )
        self.assertEqual(code, 0, out.getvalue())
        out = io.StringIO()
        code = runner.main(["--post-deploy", "--dry-run", "--json"], stdout=out)
        self.assertEqual(code, 2)
        self.assertIn("CONFLICTING_ARGUMENT", out.getvalue())

    def test_dl56_effective_features_drive_the_matrix(self):
        with tempfile.TemporaryDirectory() as tmp:
            deploy = Path(tmp) / "deploy"
            deploy.mkdir()
            state = {
                "schema_version": 1,
                "values": {
                    "deployment.deploy_dir": str(deploy),
                    "deployment.mode": "megaui",
                    "deployment.platform": "linux",
                    "access.scope": "local",
                    "traces.enabled": True,
                    "traces.scope": "project",
                    "traces.server_id": "00000000-0000-4000-8000-000000000001",
                    "oci.enabled": False,
                },
            }
            (deploy / "deploy-state.json").write_text(json.dumps(state), encoding="utf-8")
            env = {"MEGA2_DEPLOY_DIR": str(deploy), "HOME": tmp, "PATH": os.environ.get("PATH", "")}
            out = io.StringIO()
            code = runner.main(["--dry-run", "--json"], stdout=out, environ=env)
            self.assertEqual(code, 0, out.getvalue())
            payload = json.loads(out.getvalue())
            self.assertIs(payload["plan"]["features"]["traces"], True)
            self.assertIs(payload["plan"]["features"]["oci"], False)
            source = (ROOT / "scripts/deploy_local/sh_40_ops.sh").read_text(encoding="utf-8")
            self.assertNotIn('"traces": False', source)
            self.assertNotIn("traces=false", source)

    def test_dl56_bundle_order_installs_the_hook_without_prestub(self):
        wizard = (ROOT / "scripts/deploy_local/sh_10_wizard.sh").read_text(encoding="utf-8")
        self.assertIn('print_install_summary "$need_test_account"', wizard)
        self.assertIn('ui_text "本机访问" "On this device"', wizard)
        health_at = wizard.index('tui_task_start "$(ui_text "健康检查" "Health checks")"')
        summary_at = wizard.index('print_install_summary "$need_test_account"')
        self.assertLess(health_at, summary_at)
        hook_at = wizard.index("dl_install_post_deploy_summary_hook")
        define_at = wizard.index("print_install_summary()")
        self.assertLess(define_at, hook_at)
        bundle = (ROOT / "deploy-local.sh").read_text(encoding="utf-8")
        self.assertIn("dl_run_post_deploy_after_health", bundle)
        self.assertIn("# @@DL_SH40_ENTRY@@", bundle)
        ran = subprocess.run(
            ["bash", "-c", source_bundle_script(
                'declare -f print_install_summary | grep -q dl_run_post_deploy_after_health && echo HOOKED || echo NOT_HOOKED\n'
                'declare -F dl_print_install_summary_base >/dev/null && echo BASE || echo NOBASE\n'
            )],
            capture_output=True, text=True, env=isolated_env(),
        )
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertEqual(ran.stdout.split(), ["HOOKED", "BASE"])

    def test_dl56_bundle_order_pass_fail_and_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "runs"
            passed = subprocess.run(
                ["bash", "-c", source_bundle_script(
                    'dl_print_install_summary_base() { printf "summary\\n"; return 0; }\n'
                    'dl_ops_module() { printf "run\\n" >> "' + str(marker) + '"; return 0; }\n'
                    'print_install_summary 0 0 "" 1\n'
                )],
                capture_output=True, text=True, env=isolated_env(MEGA2_DEPLOY_LANG="en", TMPDIR=tmp, HOME=tmp),
            )
            self.assertEqual(passed.returncode, 0, passed.stderr + passed.stdout)
            self.assertEqual(passed.stdout.strip(), "summary")
            self.assertEqual(marker.read_text(encoding="utf-8").splitlines(), ["run"])

            failed = subprocess.run(
                ["bash", "-c", source_bundle_script(
                    'dl_print_install_summary_base() { printf "continued\\n"; return 0; }\n'
                    'dl_ops_module() { return 7; }\n'
                    'print_install_summary 0 0 "" 1\n'
                )],
                capture_output=True, text=True, env=isolated_env(TMPDIR=tmp, HOME=tmp),
            )
            self.assertEqual(failed.returncode, 7, failed.stderr + failed.stdout)
            self.assertIn("continued", failed.stdout)

            root = Path(tmp) / "authority"
            seed_manifest(root)
            off = subprocess.run(
                ["bash", "-c", source_bundle_script(
                    'dl_print_install_summary_base() { printf "summary\\n"; return 0; }\n'
                    'print_install_summary 0 0 "" 1\n'
                )],
                capture_output=True, text=True,
                env=isolated_env(
                    TMPDIR=tmp, HOME=tmp, AUTHORITY_ROOT=str(root), PROJECT="project",
                    MEGA2_POST_DEPLOY_TEST="off",
                ),
            )
            self.assertEqual(off.returncode, 0, off.stderr + off.stdout)
            document = manifest.load_manifest(manifest.manifest_path(root))
            self.assertEqual(document["tests"]["status"], "skipped")

    def test_dl56_public_skip_post_test_completes_with_durable_skip(self):
        ran = subprocess.run(
            [str(ROOT / "deploy-local.sh"), "--skip-post-test", "--help"],
            capture_output=True, text=True, env=isolated_env(HOME=str(ROOT), MEGA2_DEPLOY_LANG="en"),
        )
        self.assertEqual(ran.returncode, 0, ran.stderr + ran.stdout)
        self.assertNotIn("UNKNOWN_ARGUMENT", ran.stderr + ran.stdout)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "authority"
            seed_manifest(root)
            skipped = subprocess.run(
                ["bash", "-c", source_bundle_script(
                    'dl_print_install_summary_base() { printf "summary\\n"; return 0; }\n'
                    'print_install_summary 0 0 "" 1\n'
                )],
                capture_output=True, text=True,
                env=isolated_env(
                    TMPDIR=tmp, HOME=tmp, AUTHORITY_ROOT=str(root), PROJECT="project",
                    SKIP_POST_TEST="1", MEGA2_POST_DEPLOY_TEST="on",
                ),
            )
            self.assertEqual(skipped.returncode, 0, skipped.stderr + skipped.stdout)
            document = manifest.load_manifest(manifest.manifest_path(root))
            self.assertEqual(document["tests"]["status"], "skipped")

    def test_dl56_empty_hook_args_are_safe_on_bash(self):
        script = ROOT / "scripts" / "deploy_local" / "sh_40_ops.sh"
        with tempfile.TemporaryDirectory() as tmp:
            ran = subprocess.run(
                ["bash", "-c", 'set -u; source "$1"; dl_post_deploy_enabled; dl_post_deploy_test --skip-post-test', "_", str(script)],
                capture_output=True, text=True,
                env=isolated_env(MEGA2_POST_DEPLOY_TEST="on", HOME=tmp, TMPDIR=tmp),
            )
        self.assertNotIn("unbound variable", ran.stderr)
        self.assertEqual(ran.returncode, 0, ran.stderr + ran.stdout)

    def test_dl56_base_routes_and_manifest_guards_remain(self):
        source = (ROOT / "scripts/deploy_local/sh_40_ops.sh").read_text(encoding="utf-8")
        self.assertIn("dl_ops_entry()", source)
        self.assertIn("dl_test_public()", source)
        self.assertIn("# @@DL_SH40_ENTRY@@", source)
        self.assertNotIn("dl_post_deploy_on_usr1", source)
        self.assertNotIn("DL_POST_DEPLOY_RC_FILE", source)
        self.assertTrue(hasattr(manifest, "_DirSyncError"))
        self.assertTrue(hasattr(manifest, "_restore_override"))
        self.assertTrue(hasattr(manifest, "_published_repin"))
        self.assertTrue(hasattr(manifest, "preflight_existing_pin_refs"))
        self.assertTrue(hasattr(manifest, "validated_pin_metadata"))
        pin_source = (ROOT / "scripts/deploy_local/py/manifest.py").read_text(encoding="utf-8")
        self.assertIn("if repo != expected_repo:", pin_source)
        self.assertIn("REPIN_ROLLBACK_BLOCKED", pin_source)
        self.assertLess(pin_source.index("def sync_manifest_durable"), pin_source.index('if __name__ == "__main__":'))
        self.assertGreater(pin_source.rindex('if __name__ == "__main__":'), pin_source.index("def write_postdeploy_result"))

    def test_dl56_direct_manifest_reconcile_cli(self):
        with tempfile.TemporaryDirectory() as root:
            seed_manifest(root)
            ran = subprocess.run(
                [sys.executable, "-I", "-B", str(ROOT / "scripts/deploy_local/py/manifest.py"),
                 "reconcile", "--authority-root", str(root), "--project", "project"],
                capture_output=True, text=True, env=isolated_env(HOME=root, TMPDIR=root),
            )
            self.assertEqual(ran.returncode, 0, ran.stderr + ran.stdout)
            self.assertTrue(json.loads(ran.stdout)["reconciled"])
            self.assertNotIn("NameError", ran.stderr)

    def test_dl56_reuses_effective_snapshot_and_base_loader(self):
        self.assertFalse(hasattr(runner, "production_snapshot"))
        self.assertFalse(hasattr(runner, "_engine_snapshot_rows"))
        attached = {}

        def fake_snapshot(values, environ=None):
            attached["values"] = dict(values or {})
            return FakeServer().snapshot

        server = HttpOnlyServer()
        with mock.patch.object(ro, "snapshot_from_effective", fake_snapshot):
            result = runner.post_deploy(make_plan(), transport=server, env={}, environ={"HOME": _SAFE_TMP})
        self.assertEqual(result["status"], "pass")
        self.assertTrue(server.requests)
        self.assertIn("values", attached)
        source = (ROOT / "scripts/deploy_local/py/test_runner.py").read_text(encoding="utf-8")
        self.assertIn("snapshot_from_effective", source)
        self.assertIn("_bearer_from_values", source)
        self.assertIn("MEGA2_TRACES_BEARER", source)
        approved = runner.plan_from_effective({"traces.enabled": True, "secrets.push_token": "approved-token"})
        self.assertEqual(approved["auth"]["token"], "approved-token")

    def test_dl56_baseline_refusal_makes_no_http_call(self):
        server = FakeServer()
        server.snapshot = None
        plan = make_plan()
        result = runner.post_deploy(plan, transport=server, env={})
        self.assertEqual(server.requests, [])
        self.assertEqual(result["status"], "fail")
        self.assertEqual(result["summary"]["ignored"], 0)
        first = FakeServer()
        runner.run_mode(plan, "read-only", transport=first)
        second = FakeServer()
        runner.run_mode(plan, "read-only", transport=second)
        self.assertEqual(first.git_calls, 1)
        self.assertEqual(second.git_calls, 1)

    def test_dl56_event_detail_is_redacted_before_private_log(self):
        with tempfile.TemporaryDirectory() as root:
            seed_manifest(root)

            class Failing(FakeServer):
                def __call__(self, method, url, headers, body):
                    raise ValueError("password=FICTIONAL_CANARY")

            path = Path(root) / "events.ndjson"
            bus = runner.open_event_bus(events_path=path, run_id="dltest-redact")
            result = runner.post_deploy(
                make_plan(), transport=Failing(), state_dir=root, bus=bus, run_id="dltest-redact",
            )
            bus.close()
            self.assertEqual(result["status"], "fail")
            self.assertNotIn("FICTIONAL_CANARY", path.read_text(encoding="utf-8"))

    def test_dl56_hook_forwards_unexported_wizard_project_port_and_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            deploy_dir = Path(tmp) / "deploy"
            values = runner.load_effective_values(environ={
                "HOME": tmp,
                "MEGA2_DEPLOY_DIR": str(deploy_dir),
                "PROJECT": "krd53-test-proj",
                "DL_POST_DEPLOY_PORT_MEGA2": "50937",
                "DL_POST_DEPLOY_MODE": "storage",
                "DL_POST_DEPLOY_PLATFORM": "linux",
                "DL_POST_DEPLOY_ACCESS": "external",
                "DL_POST_DEPLOY_OCI": "true",
                "DL_POST_DEPLOY_ARTIFACTS": "true",
                "DL_POST_DEPLOY_BIND_IP": "172.18.0.1",
                "DL_POST_DEPLOY_DOMAIN": "workspace.mega2.internal",
                "DL_POST_DEPLOY_GW_GIT": "60445",
                "DL_POST_DEPLOY_GW_S3": "52061",
                "DL_POST_DEPLOY_CA_FILE": "/tmp/ca.crt",
            })
            self.assertEqual(values["deployment.project_name"], "krd53-test-proj")
            self.assertEqual(values["ports.mega2_http"], 50937)
            self.assertTrue(values["_port_explicit"])
            self.assertEqual(values["deployment.mode"], "storage-only")
            self.assertEqual(values["deployment.platform"], "linux")
            self.assertEqual(values["access.scope"], "external")
            self.assertTrue(values["oci.enabled"])
            self.assertTrue(values["artifacts.enabled"])
            plan = runner.plan_from_effective(values)
            self.assertEqual(plan["gateway_host"], "172.18.0.1")
            self.assertEqual(plan["targets"]["gateway_sni"], "workspace.mega2.internal")
            self.assertEqual(plan["targets"]["gateway_host_header"], "workspace.mega2.internal")
            self.assertEqual(plan["targets"]["gateway_web"], "60445")
            self.assertEqual(plan["targets"]["gateway_object"], "52061")
            self.assertEqual(plan["ca_file"], "/tmp/ca.crt")

            # Verify sh_40_ops.sh forwards unexported shell vars into dl_post_deploy_test.
            probe_sh = (
                source_bundle_script("")
                + '\ndl_post_deploy_test() { printf "%s|%s|%s|%s\\n" "${PROJECT:-}" "${DL_POST_DEPLOY_PORT_MEGA2:-}" "${DL_POST_DEPLOY_MODE:-}" "${DL_POST_DEPLOY_PLATFORM:-}"; }\n'
                + 'PROJECT=krd53-shell PORT_MEGA2=54321 MODE=storage-only PLATFORM=linux ACCESS="" OCI_ENABLED="" ARTIFACTS_ENABLED="" '
                + 'dl_run_post_deploy_after_health\n'
            )
            ran = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", probe_sh],
                capture_output=True, text=True,
                env=isolated_env(HOME=tmp, MEGA2_DEPLOY_DIR=str(deploy_dir), TMPDIR=tmp),
            )
            self.assertEqual(ran.returncode, 0, ran.stderr)
            self.assertEqual(ran.stdout.strip(), "krd53-shell|54321|storage-only|linux")

    def test_dl56_zero_skip_guard(self):
        tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
        skipped = []
        empty = []
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, ast.FunctionDef) and item.name.startswith("test_"):
                        names = [dec.id if isinstance(dec, ast.Name) else getattr(dec, "attr", "") for dec in item.decorator_list]
                        if any(name in {"skip", "skip" + "If", "skip" + "Unless"} for name in names):
                            skipped.append(item.name)
                        if not any(isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute) and child.func.attr.startswith("assert") for child in ast.walk(item)):
                            empty.append(item.name)
        self.assertEqual(skipped, [])
        self.assertEqual(empty, [])
        source = Path(__file__).read_text(encoding="utf-8")
        self.assertTrue(source)
        self.assertIn("def test_dl56_zero_skip_guard", source)
