import ast
import io
import json
import os
import socket
import subprocess
import tempfile
import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "deploy_local" / "py"))
import test_readonly as ro
import test_runner as runner
sys.path.insert(0, str(ROOT / "scripts"))
from deploy_local.py import app


def pkt(line):
    payload = line.encode("utf-8") + b"\n"
    return ("%04x" % (len(payload) + 4)).encode("ascii") + payload


def advertisement(capabilities=("ls-refs", "fetch=shallow", "object-format=sha256")):
    body = pkt("version 2")
    for item in capabilities:
        body += pkt(item)
    return body + b"0000"


class FakeServer:
    """HTTP double for the routes mega2 actually registers, plus a table snapshot."""

    def __init__(self, users=None, refs=None, tombstones=None, repos=None, traces=True,
                 mutate_on_first_git=False, incomplete=False, pages=None, grow=None,
                 health_status=200, health_body=None, openapi_body=None, git_status=200,
                 git_body=None):
        self.requests = []
        self.users = list(users or [])
        self.refs = list(refs or [])
        self.tombstones = list(tombstones or [])
        self.repos = list(repos or [{"repo_path": "/project", "repo_name": "project"}])
        self.traces = traces
        self.mutate_on_first_git = mutate_on_first_git
        self.grow = grow
        self.incomplete = incomplete
        self.pages = pages
        self.git_calls = 0
        self.health_status = health_status
        self.health_body = health_body
        self.openapi_body = openapi_body
        self.git_status = git_status
        self.git_body = git_body

    def snapshot(self):
        if self.incomplete:
            return {"complete": False, "refs": [], "tombstones": [], "users": [], "repos": []}
        if self.pages is not None:
            return {
                "complete": True,
                "refs": {"pages": self.pages},
                "tombstones": list(self.tombstones),
                "users": list(self.users),
                "repos": list(self.repos),
            }
        return {
            "complete": True,
            "refs": list(self.refs),
            "tombstones": list(self.tombstones),
            "users": list(self.users),
            "repos": list(self.repos),
            "refs_count": len(self.refs),
            "tombstones_count": len(self.tombstones),
            "users_count": len(self.users),
            "repos_count": len(self.repos),
        }

    def __call__(self, method, url, headers, body):
        self.requests.append((method, url, dict(headers), body))
        path = url.split("://", 1)[-1]
        path = "/" + path.split("/", 1)[1] if "/" in path else path
        if path == "/api/v1/status":
            if self.grow == "repos-before":
                self.repos.append({"repo_path": "/dltest-grown", "repo_name": "dltest-grown"})
                self.grow = None
            body = self.health_body if self.health_body is not None else json.dumps("http ready").encode()
            return {"status": self.health_status, "body": body}
        if path == "/api/openapi.json":
            body = self.openapi_body if self.openapi_body is not None else json.dumps({"openapi": "3.0.0", "paths": {}}).encode()
            return {"status": 200, "body": body}
        if path == "/api/v1/traces/capabilities":
            if not self.traces:
                return {"status": 404, "body": b"{}"}
            return {"status": 200, "body": json.dumps({"protocol": 1}).encode()}
        if path.endswith("/info/refs?service=git-upload-pack"):
            self.git_calls += 1
            if self.git_calls == 1 and (self.mutate_on_first_git or self.grow):
                kind = self.grow or "all"
                if kind in ("all", "refs"):
                    self.refs.append({"path": "/", "ref_name": "refs/heads/dltest-first"})
                if kind in ("all", "tombstones"):
                    self.tombstones.append({"path": "/", "ref_name": "refs/heads/dltest-first"})
                if kind in ("all", "users"):
                    self.users.append({"username": "dltest-first"})
                if kind == "repos":
                    self.repos.append({"repo_path": "/dltest-grown", "repo_name": "dltest-grown"})
            body = self.git_body if self.git_body is not None else advertisement()
            return {"status": self.git_status, "body": body}
        return {"status": 404, "body": b"{}"}


def make_plan(**overrides):
    document = {
        "mode": "megaui",
        "access": "local",
        "features": {"traces": False, "oci": True, "artifacts": True},
        "targets": {"core": "http://127.0.0.1:9000"},
        "auth": {"token": "fixture-token"},
        "project": "project",
    }
    document.update(overrides)
    return runner.plan_from_config(document)


class ReadOnlyWhitelistTests(unittest.TestCase):
    def test_dl16_default_mode_is_read_only(self):
        self.assertEqual(runner.DEFAULT_MODE, "read-only")
        self.assertEqual(runner.parse_args([]).mode, "read-only")
        report = runner.run_mode(make_plan(), runner.DEFAULT_MODE, dry_run=True)
        self.assertEqual(report["mode"], "read-only")
        self.assertTrue(report["dryRun"])
        cases = {row["case"] for row in report["cases"]}
        self.assertIn("git.capabilities", cases)
        self.assertIn("scope.user.delta", cases)
        titles = " ".join(row["title"] for row in report["cases"])
        self.assertIn("/api/v1/status", titles)
        self.assertNotIn("/api/v1/health", titles)

    def test_dl16_disabled_modules_emit_structured_skip(self):
        out = io.StringIO()
        summary = runner.run_mode(make_plan(), "read-only", transport=FakeServer(), stream=out)
        rows = {row["case"]: row for row in summary["cases"]}
        self.assertEqual(rows["traces.capabilities"]["status"], "skip")
        self.assertEqual(rows["traces.capabilities"]["reason"], "traces-disabled")
        self.assertIn("SKIP(traces-disabled) traces.capabilities", out.getvalue())
        self.assertEqual(rows["ssh.module"]["status"], "skip")
        self.assertEqual(rows["ssh.module"]["reason"], "ssh-disabled")
        self.assertIn("SKIP(ssh-disabled) ssh.module", out.getvalue())
        self.assertEqual(rows["webhook.module"]["reason"], "webhook-disabled")
        self.assertEqual(summary["counts"]["fail"], 0)
        self.assertIn({"case": "traces.capabilities", "reason": "traces-disabled"}, summary["skipped"])

    def test_dl16_git_probe_uses_capability_advertisement_only(self):
        server = FakeServer()
        ro._case_git_capabilities(make_plan(), server)
        self.assertEqual(len(server.requests), 1)
        method, url, headers, _ = server.requests[0]
        self.assertEqual(method, "GET")
        self.assertTrue(url.endswith("/info/refs?service=git-upload-pack"))
        self.assertNotIn("/project/info/refs", url)
        self.assertEqual(headers.get(ro.GIT_PROTOCOL_HEADER), ro.GIT_PROTOCOL_V2)
        self.assertEqual(server.git_calls, 1)
        ro.check_capability_advertisement(advertisement())
        early = pkt("version 2") + b"0000" + pkt("ls-refs") + b"0000"
        with self.assertRaises(AssertionError):
            ro.check_capability_advertisement(early)
        with self.assertRaises(AssertionError):
            ro.check_capability_advertisement(pkt("version 1") + b"0000")
        with self.assertRaises(AssertionError):
            ro.check_capability_advertisement(b"ffffversion 2")
        with self.assertRaises(AssertionError):
            ro.check_capability_advertisement(advertisement() + b" trailing")
        ref_advertisement = pkt("# service=git-upload-pack") + b"0000" + pkt("a" * 40 + " refs/heads/main") + b"0000"
        with self.assertRaises(AssertionError):
            ro.check_capability_advertisement(ref_advertisement)

    def test_dl16_git_probe_refs_and_tombstones_unchanged(self):
        server = FakeServer(
            refs=[{"path": "/", "ref_name": "refs/heads/main"}],
            tombstones=[{"path": "/", "ref_name": "refs/heads/gone"}],
        )
        summary = runner.run_mode(make_plan(), "read-only", transport=server)
        rows = {row["case"]: row for row in summary["cases"]}
        self.assertEqual(rows["git.refs"]["status"], "pass")
        self.assertEqual(rows["git.tombstones"]["status"], "pass")
        self.assertEqual(rows["suite.reconcile"]["status"], "pass")
        self.assertEqual(server.git_calls, 1)
        before = ro.capture_snapshot(make_plan(), server)
        server.refs.append({"path": "/", "ref_name": "refs/heads/dltest-after"})
        after = ro.capture_snapshot(make_plan(), server)
        with self.assertRaises(AssertionError):
            ro.assert_unchanged(before, after, "refs")

    def test_dl16_first_probe_write_is_detected(self):
        server = FakeServer(mutate_on_first_git=True)
        summary = runner.run_mode(make_plan(), "read-only", transport=server)
        self.assertEqual(summary["status"], "fail")
        rows = {row["case"]: row for row in summary["cases"]}
        self.assertEqual(rows["git.refs"]["status"], "fail")
        self.assertEqual(rows["git.tombstones"]["status"], "fail")
        self.assertEqual(rows["scope.user.delta"]["status"], "fail")
        self.assertEqual(rows["suite.reconcile"]["status"], "fail")
        self.assertEqual(server.git_calls, 1)
        self.assertIn("refs", rows["git.refs"]["detail"])
        self.assertIn("tombstones", rows["git.tombstones"]["detail"])
        self.assertIn("users", rows["scope.user.delta"]["detail"])

    def test_dl16_incomplete_snapshot_fails_closed(self):
        server = FakeServer(incomplete=True)
        summary = runner.run_mode(make_plan(), "read-only", transport=server)
        self.assertEqual(summary["status"], "fail")
        missing = FakeServer()
        missing.snapshot = lambda: {"complete": True, "refs": {}, "tombstones": [], "users": [], "repos": []}
        with self.assertRaises(ro.ProbeError) as raised:
            ro.capture_snapshot(make_plan(), missing)
        self.assertEqual(raised.exception.code, "LISTING_INCOMPLETE")

    def test_dl16_missing_snapshot_makes_no_http_call(self):
        server = FakeServer()
        server.snapshot = None
        summary = runner.run_mode(make_plan(), "read-only", transport=server)
        self.assertEqual(server.requests, [])
        self.assertEqual(summary["status"], "fail")
        self.assertEqual(summary["ignored"], 0)
        rows = {row["case"]: row for row in summary["cases"]}
        self.assertEqual(rows["suite.reconcile"]["status"], "fail")
        self.assertIn("SNAPSHOT_SOURCE_REQUIRED", rows["suite.reconcile"]["detail"])
        bare = ro.snapshot_from_effective({"database.mode": "local"}, {})
        with self.assertRaises(ro.ProbeError) as raised:
            bare()
        self.assertEqual(raised.exception.code, "SNAPSHOT_SOURCE_REQUIRED")

    def test_dl16_probe_failure_still_reconciles(self):
        server = FakeServer(health_status=500, health_body=b"no")
        summary = runner.run_mode(make_plan(), "read-only", transport=server)
        rows = {row["case"]: row for row in summary["cases"]}
        self.assertEqual(rows["http.health"]["status"], "fail")
        self.assertEqual(rows["suite.reconcile"]["status"], "pass")
        self.assertEqual(server.git_calls, 1)

    def test_dl16_one_table_growth_names_the_case(self):
        for kind, case in (("refs", "git.refs"), ("tombstones", "git.tombstones"), ("users", "scope.user.delta")):
            server = FakeServer(grow=kind)
            summary = runner.run_mode(make_plan(), "read-only", transport=server)
            rows = {row["case"]: row for row in summary["cases"]}
            self.assertEqual(rows[case]["status"], "fail", kind)
            self.assertIn(kind, rows[case]["detail"])
            self.assertEqual(rows["suite.reconcile"]["status"], "fail", kind)
            for other, other_case in (("refs", "git.refs"), ("tombstones", "git.tombstones"), ("users", "scope.user.delta")):
                if other == kind:
                    continue
                self.assertEqual(rows[other_case]["status"], "pass", other)
        repos = FakeServer(grow="repos-before")
        summary = runner.run_mode(make_plan(), "read-only", transport=repos)
        rows = {row["case"]: row for row in summary["cases"]}
        self.assertEqual(rows["api.repos"]["status"], "fail")
        self.assertIn("repos", rows["api.repos"]["detail"])
        self.assertEqual(rows["suite.reconcile"]["status"], "fail")

    def test_dl16_pagination_sees_rows_past_the_first_page(self):
        pages = [
            {"items": [{"path": "/", "ref_name": "refs/heads/r" + str(i)} for i in range(200)], "next": "1"},
            {"items": [{"path": "/", "ref_name": "refs/heads/tail"}], "next": None, "complete": True},
        ]
        server = FakeServer(pages=pages)
        snap = ro.capture_snapshot(make_plan(), server)
        self.assertEqual(snap["refs"]["count"], 201)
        server.pages = [
            {"items": [{"path": "/", "ref_name": "refs/heads/r" + str(i)} for i in range(200)], "next": "1"},
            {"items": [
                {"path": "/", "ref_name": "refs/heads/tail"},
                {"path": "/", "ref_name": "refs/heads/dltest-late"},
            ], "complete": True},
        ]
        summary = runner.run_mode(make_plan(), "read-only", transport=server)
        # The second capture inside the run sees the extra tail row only if the
        # fake mutates between captures. Drive the comparison directly.
        grown = FakeServer(pages=server.pages)
        before = {"refs": snap["refs"]}
        after = ro.capture_snapshot(make_plan(), grown)
        with self.assertRaises(AssertionError):
            ro.assert_unchanged(before, after, "refs")
        self.assertEqual(summary["counts"]["fail"], 0)
        missing = FakeServer(pages=[{"items": []}, {"items": [{"path": "/", "ref_name": "refs/heads/dltest-tail"}], "complete": True}])
        with self.assertRaises(ro.ProbeError) as raised:
            ro.capture_snapshot(make_plan(), missing)
        self.assertEqual(raised.exception.code, "LISTING_INCOMPLETE")
        skipped = FakeServer(pages=[
            {"items": [{"path": "/", "ref_name": "refs/heads/a"}], "next": "2"},
            {"items": [{"path": "/", "ref_name": "refs/heads/skipped"}], "next": "2"},
            {"items": [], "complete": True},
        ])
        with self.assertRaises(ro.ProbeError) as raised:
            ro.capture_snapshot(make_plan(), skipped)
        self.assertIn("skipped", str(raised.exception).lower())
        stalled = FakeServer(pages=[
            {"items": [{"path": "/", "ref_name": "refs/heads/a"}], "next": "1"},
            {"items": [], "next": "1"},
        ])
        with self.assertRaises(ro.ProbeError) as raised:
            ro.capture_snapshot(make_plan(), stalled)
        self.assertEqual(raised.exception.code, "LISTING_CURSOR_STALLED")
        mismatch = FakeServer()

        def bad_count():
            doc = FakeServer.snapshot(mismatch)
            doc["refs_count"] = doc["refs_count"] + 1
            return doc

        mismatch.snapshot = bad_count
        with self.assertRaises(ro.ProbeError) as raised:
            ro.capture_snapshot(make_plan(), mismatch)
        self.assertEqual(raised.exception.code, "LISTING_INCOMPLETE")

    def test_dl16_traces_capabilities_only_when_enabled(self):
        disabled = FakeServer()
        summary = runner.run_mode(make_plan(), "read-only", transport=disabled)
        paths = [url for _, url, _, _ in disabled.requests]
        self.assertFalse(any("/api/v1/traces/" in url for url in paths))
        rows = {row["case"]: row for row in summary["cases"]}
        self.assertEqual(rows["traces.capabilities"]["status"], "skip")

        enabled = FakeServer(traces=True)
        summary = runner.run_mode(make_plan(features={"traces": True}), "read-only", transport=enabled)
        rows = {row["case"]: row for row in summary["cases"]}
        self.assertEqual(rows["traces.capabilities"]["status"], "pass")
        traces_calls = [entry for entry in enabled.requests if "/api/v1/traces/capabilities" in entry[1]]
        self.assertEqual(len(traces_calls), 1)
        self.assertEqual(traces_calls[0][2].get("Authorization"), "Bearer fixture-token")

        bare = FakeServer(traces=True)
        summary = runner.run_mode(make_plan(features={"traces": True}, auth={}), "read-only", transport=bare)
        rows = {row["case"]: row for row in summary["cases"]}
        self.assertEqual(rows["traces.capabilities"]["status"], "fail")
        self.assertFalse(any("/api/v1/traces/" in url for _, url, _, _ in bare.requests))

        effective = runner.plan_from_effective({"traces.enabled": True})
        server = FakeServer(traces=True)
        summary = runner.run_mode(effective, "read-only", transport=server)
        rows = {row["case"]: row for row in summary["cases"]}
        self.assertEqual(rows["traces.capabilities"]["status"], "fail")
        self.assertFalse(any("/api/v1/traces/" in url for _, url, _, _ in server.requests))
        approved = runner.plan_from_effective({"traces.enabled": True, "secrets.push_token": "approved-token"})
        server = FakeServer(traces=True)
        summary = runner.run_mode(approved, "read-only", transport=server)
        rows = {row["case"]: row for row in summary["cases"]}
        self.assertEqual(rows["traces.capabilities"]["status"], "pass")
        traces_calls = [entry for entry in server.requests if "/api/v1/traces/capabilities" in entry[1]]
        self.assertEqual(traces_calls[0][2].get("Authorization"), "Bearer approved-token")

    def test_dl16_no_delete_in_readonly_scope(self):
        server = FakeServer()
        client = ro.ReadOnlyClient(server, "http://127.0.0.1:9000")
        with self.assertRaises(ro.WriteAttempt):
            client.request("DELETE", "/api/v1/tags/dltest-probe")
        self.assertEqual(server.requests, [])
        live = FakeServer()
        summary = runner.run_mode(make_plan(), "read-only", transport=live)
        self.assertEqual(summary["counts"]["fail"], 0)
        self.assertTrue(live.requests)
        for method, url, _, _ in live.requests:
            self.assertIn(method, ro.READ_ONLY_METHODS)
            self.assertNotIn("/api/v1/health", url)
            self.assertNotIn("/api/v1/repos?", url)
            self.assertNotIn("/api/v1/users", url)
            self.assertNotIn("/api/v1/refs", url)
            self.assertNotIn("/api/v1/tombstones", url)
        self.assertTrue(any(url.endswith("/api/v1/status") for _, url, _, _ in live.requests))

    def test_dl16_test_scope_user_delta_zero(self):
        server = FakeServer(users=[{"username": "tester"}])
        ro._case_user_delta(make_plan(), server)
        before = ro.capture_snapshot(make_plan(), server)
        server.users.append({"username": "dltest-beta"})
        after = ro.capture_snapshot(make_plan(), server)
        with self.assertRaises(AssertionError):
            ro.assert_unchanged(before, after, "users")

    def test_dl16_string_false_does_not_enable_traces(self):
        plan = runner.plan_from_config({"features": {"traces": "false"}})
        self.assertIs(plan["features"]["traces"], False)
        report = runner.run_mode(plan, "read-only", dry_run=True)
        row = {item["case"]: item for item in report["cases"]}
        self.assertEqual(row["traces.capabilities"]["decision"], "SKIP")
        with self.assertRaises(runner.Refusal) as raised:
            runner.plan_from_config({"features": [1]})
        self.assertEqual(raised.exception.code, "INVALID_INPUT")

    def test_dl16_linux_and_macos_core_ports(self):
        linux = runner.plan_from_effective({
            "deployment.mode": "megaui",
            "deployment.platform": "linux",
            "ports.mega2_http": 9000,
            "access.scope": "local",
        })
        mac = runner.plan_from_effective({
            "deployment.mode": "megaui",
            "deployment.platform": "macos",
            "ports.mega2_http": 9000,
            "mega2.public_url": "http://127.0.0.1:9000",
            "access.scope": "local",
            "_port_explicit": True,
        })
        self.assertEqual(linux["targets"]["core"], "http://127.0.0.1:8000")
        self.assertEqual(mac["targets"]["core"], "http://127.0.0.1:9000")
        explicit = runner.plan_from_effective({
            "deployment.mode": "megaui",
            "deployment.platform": "linux",
            "ports.mega2_http": 9123,
            "_port_explicit": True,
        })
        omitted = runner.plan_from_effective({
            "deployment.mode": "megaui",
            "deployment.platform": "linux",
        })
        self.assertEqual(explicit["targets"]["core"], "http://127.0.0.1:9123")
        self.assertEqual(omitted["targets"]["core"], "http://127.0.0.1:8000")
        self.assertEqual(ro.default_core_target("linux", None), "http://127.0.0.1:8000")
        self.assertEqual(ro.default_core_target("macos", None), "http://127.0.0.1:9000")

    def test_dl16_effective_state_selects_traces(self):
        with tempfile.TemporaryDirectory() as tmp:
            deploy = Path(tmp) / "deploy"
            deploy.mkdir()
            state = {
                "schema_version": 1,
                "values": {
                    "deployment.deploy_dir": str(deploy),
                    "deployment.mode": "storage-only",
                    "deployment.platform": "linux",
                    "access.scope": "external",
                    "traces.enabled": True,
                    "traces.scope": "project",
                    "traces.server_id": "00000000-0000-4000-8000-000000000001",
                },
            }
            (deploy / "deploy-state.json").write_text(json.dumps(state), encoding="utf-8")
            env = {"MEGA2_DEPLOY_DIR": str(deploy), "HOME": tmp, "PATH": os.environ.get("PATH", "")}
            out = io.StringIO()
            code = runner.main(["--dry-run", "--json"], stdout=out, environ=env)
            self.assertEqual(code, 0, out.getvalue())
            payload = json.loads(out.getvalue())
            rows = {row["case"]: row for row in payload["cases"]}
            self.assertEqual(rows["traces.capabilities"]["decision"], "run")
            self.assertEqual(payload["plan"]["mode"], "storage-only")
            self.assertEqual(payload["plan"]["core"], "http://127.0.0.1:8000")

    def test_dl16_non_tty_stdin_is_not_read(self):
        class Guard:
            def __init__(self):
                self.reads = 0

            def isatty(self):
                return False

            def read(self):
                self.reads += 1
                raise AssertionError("implicit stdin read")

        guard = Guard()
        out = io.StringIO()
        previous = sys.stdin
        sys.stdin = guard
        try:
            with tempfile.TemporaryDirectory() as tmp:
                code = runner.main(["--dry-run", "--json"], stdin=None, stdout=out,
                                   environ={"HOME": tmp, "PATH": os.environ.get("PATH", ""), "MEGA2_DEPLOY_DIR": tmp})
        finally:
            sys.stdin = previous
        self.assertEqual(guard.reads, 0)
        self.assertEqual(code, 0, out.getvalue())
        self.assertIn("dryRun", out.getvalue())
        # An explicit stdin document is still accepted.
        out = io.StringIO()
        code = runner.main(
            ["--dry-run", "--json"],
            stdin=io.StringIO(json.dumps({"mode": "megaui", "features": {"traces": False},
                                          "targets": {"core": "http://127.0.0.1:9000"}})),
            stdout=out,
        )
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out.getvalue())["dryRun"])

    def test_dl16_dry_run_matrix_prints_whitelist_json(self):
        def forbidden(*_args):
            raise AssertionError("dry-run must not touch the network")

        report = runner.run_mode(make_plan(features={"traces": True}), "read-only", dry_run=True, transport=forbidden)
        rows = {row["case"]: row for row in report["cases"]}
        self.assertEqual(rows["traces.capabilities"]["decision"], "run")
        out = io.StringIO()
        code = runner.main(
            ["--mode=read-only", "--dry-run", "--json"],
            transport_factory=forbidden,
            stdin=io.StringIO(json.dumps({"mode": "megaui", "features": {"traces": False},
                                          "targets": {"core": "http://127.0.0.1:9000"}})),
            stdout=out,
        )
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["dryRun"])
        plain = io.StringIO()
        code = runner.main(["--dry-run"], stdin=io.StringIO(json.dumps({"mode": "megaui", "features": {"traces": False},
                                                                        "targets": {"core": "http://127.0.0.1:9000"}})), stdout=plain)
        self.assertEqual(code, 0)
        self.assertIn("mode=read-only", plain.getvalue())
        self.assertIn("run http.health", plain.getvalue())
        self.assertIn("SKIP(traces-disabled) traces.capabilities", plain.getvalue())

    def test_dl16_invalid_config_reports_structured_error(self):
        out = io.StringIO()
        code = runner.main(["--dry-run", "--json"], stdin=io.StringIO(json.dumps({"mode": "unsupported"})), stdout=out)
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out.getvalue())["error"]["code"], "INVALID_DEPLOY_MODE")

    def test_dl16_public_cli_boundary_and_adapter(self):
        script = ROOT / "deploy-local.sh"
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        proc = subprocess.run(
            ["bash", str(script), "test", "--mode=read-only", "--dry-run", "--json"],
            capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL, timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["mode"], "read-only")
        self.assertTrue(payload["dryRun"])
        self.assertIn("http.health", {row["case"] for row in payload["cases"]})
        plain = subprocess.run(
            ["bash", str(script), "test", "--dry-run"],
            capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL, timeout=60,
        )
        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertIn("mode=read-only", plain.stdout)
        self.assertIn("run http.health", plain.stdout)
        source = (ROOT / "scripts/deploy_local/sh_40_ops.sh").read_text(encoding="utf-8")
        self.assertIn("dl_test_cli()", source)
        self.assertIn("dl_test_public()", source)
        self.assertIn("dl_ops_module test_runner", source)
        self.assertIn(128, app.DELIVERED_CLOSURES)
        calls = []
        route = "REVERSIBLE_WRITE_NOT_YET_ENABLED"
        rc = app.cli_main(["test", "--mode=reversible-write"], stdout=io.StringIO(), stderr=io.StringIO(),
                          environ={}, handlers={route: lambda args, err: calls.append(args)})
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [["test", "--mode=reversible-write"]])
        self.assertTrue(callable(app.LIFECYCLE_HANDLERS.get(route)), "missing reversible-write CLI handler")

    def test_dl16_public_default_is_read_only_json(self):
        script = ROOT / "deploy-local.sh"
        env = {"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", "/tmp"), "PYTHONDONTWRITEBYTECODE": "1"}
        proc = subprocess.run(
            ["bash", str(script), "test", "--dry-run", "--json"],
            capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL, timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["mode"], "read-only")
        self.assertTrue(payload["dryRun"])

    def test_dl16_reversible_write_pre_unlock(self):
        stderr = io.StringIO()
        rc = app.cli_main(["test", "--mode=reversible-write"], stdout=io.StringIO(), stderr=stderr,
                          environ={}, stage=17, unlocked=())
        self.assertEqual(rc, 78)
        self.assertEqual(json.loads(stderr.getvalue())["error"]["code"], "REVERSIBLE_WRITE_NOT_YET_ENABLED")

    def test_dl16_write_attempt_uses_exact_code(self):
        client = ro.ReadOnlyClient(FakeServer(), "http://127.0.0.1:9000")
        with self.assertRaises(ro.WriteAttempt) as raised:
            client.request("DELETE", "/api/v1/tags/dltest-probe")
        self.assertEqual(raised.exception.code, "READ_ONLY_WRITE_REFUSED")

    def test_dl16_redirect_is_refused(self):
        def redirect(method, url, headers, body):
            return {"status": 302, "headers": {"Location": "http://example.invalid/"}, "body": b""}

        client = ro.ReadOnlyClient(redirect, "http://127.0.0.1:9000")
        with self.assertRaises(ro.ProbeError) as raised:
            client.request("GET", "/api/v1/status")
        self.assertEqual(raised.exception.code, "REDIRECT_REFUSED")

    def test_dl16_zero_skip_guard(self):
        tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
        banned = {"skip", "skip" + "If", "skip" + "Unless", "skip" + "Test", "SkipTest"}
        skipped = []
        empty = []

        def _label(node):
            if isinstance(node, ast.Name):
                return node.id
            if isinstance(node, ast.Attribute):
                return node.attr
            if isinstance(node, ast.Call):
                return _label(node.func)
            return ""

        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, ast.FunctionDef) and item.name.startswith("test_"):
                        labels = [_label(dec) for dec in item.decorator_list]
                        if any(label in banned for label in labels):
                            skipped.append(item.name)
                        raised = [child for child in ast.walk(item) if isinstance(child, ast.Raise)]
                        if any(_label(getattr(child, "exc", None)) in banned for child in raised):
                            skipped.append(item.name)
                        calls = [child for child in ast.walk(item) if isinstance(child, ast.Call)]
                        if any(_label(child) in banned for child in calls):
                            skipped.append(item.name)
                        if not any(isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)
                                   and str(child.func.attr).startswith("assert") for child in ast.walk(item)):
                            empty.append(item.name)
        self.assertEqual(skipped, [])
        self.assertEqual(empty, [])
        self.assertNotIn("SkipTest", Path(__file__).read_text(encoding="utf-8").split("banned =", 1)[0])


    def test_dl16_probe_bodies_and_redirect_are_required(self):
        health = FakeServer(health_body=json.dumps({"ok": True}).encode())
        summary = runner.run_mode(make_plan(), "read-only", transport=health)
        rows = {row["case"]: row for row in summary["cases"]}
        self.assertEqual(rows["http.health"]["status"], "fail")
        opened = FakeServer(openapi_body=json.dumps({"openapi": "3.0.0"}).encode())
        summary = runner.run_mode(make_plan(), "read-only", transport=opened)
        rows = {row["case"]: row for row in summary["cases"]}
        self.assertEqual(rows["http.openapi"]["status"], "fail")
        status = FakeServer(git_status=500, git_body=advertisement())
        summary = runner.run_mode(make_plan(), "read-only", transport=status)
        rows = {row["case"]: row for row in summary["cases"]}
        self.assertEqual(rows["git.capabilities"]["status"], "fail")
        self.assertEqual(status.git_calls, 1)
        early = FakeServer(git_body=pkt("version 2") + b"0000" + pkt("ls-refs") + b"0000")
        summary = runner.run_mode(make_plan(), "read-only", transport=early)
        rows = {row["case"]: row for row in summary["cases"]}
        self.assertEqual(rows["git.capabilities"]["status"], "fail")
        bare = FakeServer(git_body=advertisement(()))
        summary = runner.run_mode(make_plan(), "read-only", transport=bare)
        rows = {row["case"]: row for row in summary["cases"]}
        self.assertEqual(rows["git.capabilities"]["status"], "fail")
        null_paths = FakeServer(openapi_body=b'{"paths":null}')
        summary = runner.run_mode(make_plan(), "read-only", transport=null_paths)
        rows = {row["case"]: row for row in summary["cases"]}
        self.assertEqual(rows["http.openapi"]["status"], "fail")
        plan = make_plan()
        first = FakeServer()
        runner.run_mode(plan, "read-only", transport=first)
        second = FakeServer()
        runner.run_mode(plan, "read-only", transport=second)
        self.assertEqual(first.git_calls, 1)
        self.assertEqual(second.git_calls, 1)
        handler = ro._NoRedirect()
        request = urllib.request.Request("http://127.0.0.1/api/v1/status")
        with self.assertRaises(ro.ProbeError) as raised:
            handler.redirect_request(request, None, 302, "Found", {}, "http://example.invalid/")
        self.assertEqual(raised.exception.code, "REDIRECT_REFUSED")

    def test_dl16_nested_config_dotenv_and_env_precedence(self):
        with tempfile.TemporaryDirectory() as tmp:
            deploy = Path(tmp) / "deploy"
            deploy.mkdir()
            nested = Path(tmp) / "nested.json"
            nested.write_text(json.dumps({
                "deployment": {"mode": "storage-only", "platform": "macos"},
                "ports": {"mega2_http": 9123},
                "ssh": {"enabled": False},
            }), encoding="utf-8")
            dotenv = Path(tmp) / "stack.env"
            dotenv.write_text("MEGA2_SSH_ENABLED=true\n", encoding="utf-8")
            env = {"HOME": tmp, "PATH": os.environ.get("PATH", ""), "MEGA2_DEPLOY_DIR": str(deploy)}
            out = io.StringIO()
            code = runner.main(["--config", str(nested), "--dry-run", "--json"], stdout=out, environ=env)
            self.assertEqual(code, 0, out.getvalue())
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["plan"]["mode"], "storage-only")
            self.assertEqual(payload["plan"]["core"], "http://127.0.0.1:9123")
            self.assertIs(payload["plan"]["features"]["ssh"], False)
            env["MEGA2_SSH_ENABLED"] = "true"
            out = io.StringIO()
            code = runner.main(["--config", str(nested), "--dry-run", "--json"], stdout=out, environ=env)
            self.assertEqual(code, 0, out.getvalue())
            payload = json.loads(out.getvalue())
            self.assertIs(payload["plan"]["features"]["ssh"], True)
            self.assertEqual(payload["plan"]["core"], "http://127.0.0.1:9123")
            dotenv_env = {"HOME": tmp, "PATH": os.environ.get("PATH", ""), "MEGA2_DEPLOY_DIR": str(deploy)}
            out = io.StringIO()
            code = runner.main(["--config", str(dotenv), "--dry-run", "--json"], stdout=out, environ=dotenv_env)
            self.assertEqual(code, 0, out.getvalue())
            payload = json.loads(out.getvalue())
            self.assertIs(payload["plan"]["features"]["ssh"], True)

    def test_dl16_external_dsn_binds_application_database(self):
        values = {
            "database.mode": "external",
            "database.external_admin_url": "postgresql://control@db.example/postgres",
            "database.external_mega2_url": "postgresql://app@db.example/mega2?sslmode=verify-full",
            "database.sslmode": "verify-full",
        }
        url = ro.resolve_postgres_url(values, {})
        self.assertIn("/mega2", url)
        self.assertNotIn("/postgres", url)
        env, database = ro._libpq_env(url, values, {})
        self.assertEqual(database, "mega2")
        self.assertEqual(env["PGDATABASE"], "mega2")
        self.assertEqual(env["PGSSLMODE"], "verify-full")
        filled, _ = ro._libpq_env(
            "postgresql://app@db.example/mega2",
            {"database.sslmode": "require"},
            {},
        )
        self.assertEqual(filled["PGSSLMODE"], "require")
        with self.assertRaises(ro.ProbeError) as raised:
            ro.resolve_postgres_url({
                "database.mode": "external",
                "database.external_admin_url": "postgresql://control@db.example/postgres",
            }, {})
        self.assertEqual(raised.exception.code, "SNAPSHOT_SOURCE_REQUIRED")
        self.assertIn("identity cannot be proven", raised.exception.message)
        with tempfile.TemporaryDirectory() as tmp:
            secrets = Path(tmp) / "secrets" / "mega2"
            secrets.mkdir(parents=True)
            (secrets / "mega2.env").write_text(
                "MEGA_DATABASE__DB_URL=postgresql://app@db.example/mega2?sslmode=require\n",
                encoding="utf-8",
            )
            provisioned = ro.resolve_postgres_url({
                "database.mode": "external",
                "deployment.deploy_dir": tmp,
                "deployment.project_name": "mega2",
            }, {})
            self.assertIn("sslmode=require", provisioned)
            self.assertIn("/mega2", provisioned)

    def test_dl16_pgpassword_falls_back_to_process_environ(self):
        previous = os.environ.get("PGPASSWORD")
        os.environ["PGPASSWORD"] = "from-process"
        try:
            password = ro._postgres_password({"database.mode": "local"}, None)
        finally:
            if previous is None:
                os.environ.pop("PGPASSWORD", None)
            else:
                os.environ["PGPASSWORD"] = previous
        self.assertEqual(password, "from-process")
        source = ro.snapshot_from_effective({"database.mode": "local"}, None)
        self.assertTrue(callable(source))

    def test_dl16_unpublished_postgres_uses_compose_exec(self):
        closed = socket.socket()
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
        closed.close()
        seen = {}

        def fake_run(argv, input=None, capture_output=None, text=None, env=None, timeout=None, check=None):
            seen["argv"] = list(argv)
            seen["password"] = env["PGPASSWORD"]
            seen["input"] = input
            class Result:
                returncode = 0
                stdout = json.dumps({
                    "complete": True, "repos": [], "refs": [], "tombstones": [], "users": [],
                })
                stderr = ""
            return Result()

        previous = ro.subprocess.run
        ro.subprocess.run = fake_run
        try:
            document = ro._read_postgres_snapshot(
                "postgresql://mega2:secret@127.0.0.1:%s/mega2" % port,
                {"database.mode": "local", "deployment.project_name": "mega2"},
                {"PATH": os.environ.get("PATH", "")},
            )
        finally:
            ro.subprocess.run = previous
        self.assertTrue(document["complete"])
        self.assertEqual(seen["argv"][:6], ["docker", "compose", "-p", "mega2", "exec", "-T"])
        self.assertEqual(seen["password"], "secret")
        self.assertEqual(seen["argv"][6:8], ["-e", "PGPASSWORD"])
        self.assertFalse(any("secret" in arg for arg in seen["argv"]))
        self.assertIn("postgres", seen["argv"])
        self.assertIn("psql", seen["argv"])
        self.assertIn("BEGIN READ ONLY", seen["input"])
        self.assertIn("mega_refs", seen["input"])
        self.assertIn("ROLLBACK", seen["input"])

    def test_dl16_production_runner_main_records_snapshot_sql(self):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                return

            def do_GET(self):
                if self.path == "/api/v1/status":
                    body = b'"http ready"'
                elif self.path == "/api/openapi.json":
                    body = b'{"openapi":"3.0.0","paths":{}}'
                elif self.path.startswith("/info/refs?service=git-upload-pack"):
                    body = advertisement()
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        pg_listener = socket.socket()
        pg_listener.bind(("127.0.0.1", 0))
        pg_listener.listen(16)
        pg_listener.settimeout(0.2)
        stop_pg = threading.Event()

        def _accept_pg():
            while not stop_pg.is_set():
                try:
                    conn, _addr = pg_listener.accept()
                except OSError:
                    continue
                conn.close()

        threading.Thread(target=_accept_pg, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                deploy = Path(tmp) / "deploy"
                secrets = deploy / "secrets" / "mega2"
                secrets.mkdir(parents=True)
                shim = Path(tmp) / "bin"
                shim.mkdir()
                log = Path(tmp) / "psql.log"
                count = Path(tmp) / "psql.count"
                count.write_text("0", encoding="utf-8")
                psql = shim / "psql"
                psql.write_text(
                    "#!/usr/bin/env python3\n"
                    "import json, os, sys\n"
                    "root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))\n"
                    "sql = sys.stdin.read()\n"
                    "open(os.path.join(root, 'psql.log'), 'a', encoding='utf-8').write(sql + '\\n--END--\\n')\n"
                    "path = os.path.join(root, 'psql.count')\n"
                    "n = int(open(path, encoding='utf-8').read() or '0') + 1\n"
                    "open(path, 'w', encoding='utf-8').write(str(n))\n"
                    "grow = os.path.join(root, 'psql.grow')\n"
                    "refs = []\n"
                    "if os.path.exists(grow) and n > 1:\n"
                    "    refs = [{'path': '/', 'ref_name': 'refs/heads/dltest-grown'}]\n"
                    "print(json.dumps({'complete': True, 'repos': [], 'refs': refs, 'tombstones': [], 'users': []}))\n",
                    encoding="utf-8",
                )
                psql.chmod(0o755)
                state = {
                    "schema_version": 1,
                    "values": {
                        "deployment.deploy_dir": str(deploy),
                        "deployment.mode": "storage-only",
                        "deployment.platform": "linux",
                        "deployment.project_name": "mega2",
                        "access.scope": "local",
                        "database.mode": "local",
                        "ports.mega2_http": httpd.server_address[1],
                        "ports.postgres": pg_listener.getsockname()[1],
                        "traces.enabled": False,
                    },
                }
                (deploy / "deploy-state.json").write_text(json.dumps(state), encoding="utf-8")
                (secrets / "postgres.env").write_text("POSTGRES_PASSWORD=secret\n", encoding="utf-8")
                env = {
                    "HOME": tmp,
                    "PATH": str(shim) + os.pathsep + os.environ.get("PATH", ""),
                    "MEGA2_DEPLOY_DIR": str(deploy),
                    "PYTHONDONTWRITEBYTECODE": "1",
                }
                out = io.StringIO()
                code = runner.main(["--json"], stdout=out, environ=env)
                self.assertEqual(code, 0, out.getvalue())
                recorded = log.read_text(encoding="utf-8")
                self.assertIn("BEGIN READ ONLY", recorded)
                self.assertIn("mega_refs", recorded)
                self.assertIn("mega_ref_tombstones", recorded)
                self.assertIn("access_token", recorded)
                self.assertIn("ssh_keys", recorded)
                self.assertIn("ROLLBACK", recorded)
                self.assertGreaterEqual(recorded.count("--END--"), 2)
                log.write_text("", encoding="utf-8")
                count.write_text("0", encoding="utf-8")
                (Path(tmp) / "psql.grow").write_text("1", encoding="utf-8")
                grown = io.StringIO()
                code = runner.main(["--json"], stdout=grown, environ=env)
                self.assertEqual(code, 1, grown.getvalue())
                payload = json.loads(grown.getvalue())
                self.assertEqual(payload["status"], "fail")
                self.assertTrue(any(row["status"] == "fail" for row in payload["cases"]))
        finally:
            stop_pg.set()
            httpd.shutdown()
            httpd.server_close()
            pg_listener.close()


class W34PlanConfigEdgeTests(unittest.TestCase):

    def test_w34_plan_defaults_and_bool_features(self):
        plan = runner.plan_from_config({})
        self.assertEqual(plan["mode"], "megaui")
        self.assertEqual(plan["access"], "local")
        self.assertEqual(plan["scope_prefix"], runner.TEST_SCOPE_PREFIX)
        self.assertEqual(plan["project"], "mega2")
        self.assertTrue(all(value is False for value in plan["features"].values()))
        coerced = runner.plan_from_config({"features": {"traces": 1, "oci": "yes", "web": 0}})
        self.assertIs(coerced["features"]["traces"], True)
        self.assertIs(coerced["features"]["oci"], True)
        self.assertIs(coerced["features"]["web"], False)

    def test_w34_plan_refuses_unknown_mode_and_access(self):
        with self.assertRaises(runner.TestConfigError) as caught:
            runner.plan_from_config({"mode": "cluster"})
        self.assertEqual(caught.exception.code, "INVALID_DEPLOY_MODE")
        with self.assertRaises(runner.TestConfigError) as caught:
            runner.plan_from_config({"access": "public"})
        self.assertEqual(caught.exception.code, "INVALID_ACCESS")

    def test_w34_plan_refuses_scope_outside_dltest_namespace(self):
        for prefix in ("prod-", "dltest", "test-", "DLTEST-x"):
            with self.subTest(prefix=prefix):
                with self.assertRaises(runner.TestConfigError) as caught:
                    runner.plan_from_config({"test_scope": {"prefix": prefix}})
                self.assertEqual(caught.exception.code, "INVALID_TEST_SCOPE")

    def test_w34_plan_empty_scope_falls_back_to_dltest_prefix(self):
        for scope in ({"prefix": None}, {}):
            with self.subTest(scope=scope):
                plan = runner.plan_from_config({"test_scope": scope})
                self.assertEqual(plan["scope_prefix"], runner.TEST_SCOPE_PREFIX)
        with self.assertRaises(runner.TestConfigError) as caught:
            runner.plan_from_config({"test_scope": {"prefix": ""}})
        self.assertEqual(caught.exception.code, "INVALID_TEST_SCOPE")

    def test_w34_plan_view_is_redacted_and_sorted(self):
        plan = runner.plan_from_config({"targets": {"core": "http://x", "ca_file": "/ca"},
                                        "auth": {"token": "secret", "user": "u"}})
        view = runner.plan_view(plan)
        self.assertEqual(view["targets"], ["ca_file", "core"])
        self.assertEqual(view["auth"], ["token", "user"])
        self.assertNotIn("secret", json.dumps(view))

    def test_w34_new_run_id_stays_in_dltest_namespace(self):
        run_id = runner.new_run_id()
        self.assertTrue(run_id.startswith(runner.TEST_SCOPE_PREFIX))
        self.assertNotEqual(run_id, runner.new_run_id())


class ScopeFilterTests(unittest.TestCase):
    def test_dl127_foreign_growth_is_ignored(self):
        server = FakeServer(
            users=[{"username": "tester"}, {"username": "foreign-old"}],
            refs=[{"path": "/", "ref_name": "refs/heads/main"}],
        )
        before = ro.capture_snapshot(make_plan(), server)
        server.users.append({"username": "foreign-new"})
        server.refs.append({"path": "/", "ref_name": "refs/heads/other"})
        after = ro.capture_snapshot(make_plan(), server)
        ignored = ro.reconcile_scope(before, after, "dltest-")
        self.assertEqual(ignored, 2)
        out = io.StringIO()
        server = FakeServer(users=[{"username": "tester"}])
        original = server.snapshot
        grown = {"done": False}

        def snapshot_and_grow():
            if server.requests and not grown["done"]:
                server.users.append({"username": "foreign-live"})
                grown["done"] = True
            return original()

        server.snapshot = snapshot_and_grow
        summary = runner.run_mode(make_plan(), "read-only", transport=server, stream=out)
        self.assertEqual(summary["status"], "pass")
        self.assertEqual(summary["ignored"], 1)
        self.assertIn("# ignored 1 foreign row(s)", out.getvalue())

    def test_dl127_owned_growth_fails_and_keeps_ignored(self):
        server = FakeServer(users=[{"username": "tester"}])
        before = ro.capture_snapshot(make_plan(), server)
        server.users.append({"username": "foreign-new"})
        server.users.append({"username": "dltest-leak"})
        after = ro.capture_snapshot(make_plan(), server)
        with self.assertRaises(AssertionError) as raised:
            ro.reconcile_scope(before, after, "dltest-")
        self.assertEqual(raised.exception.ignored, 1)
        out = io.StringIO()
        live = FakeServer(users=[{"username": "tester"}])
        base_snapshot = live.snapshot
        grown = {"done": False}

        def growing():
            if live.requests and not grown["done"]:
                live.users.append({"username": "foreign-live"})
                live.users.append({"username": "dltest-leak"})
                grown["done"] = True
            return base_snapshot()

        live.snapshot = growing
        summary = runner.run_mode(make_plan(), "read-only", transport=live, stream=out)
        self.assertEqual(summary["status"], "fail")
        self.assertEqual(summary["ignored"], 1)
        self.assertIn("# ignored 1 foreign row(s)", out.getvalue())
        self.assertIn("ignored", summary)

    def test_dl127_preexisting_foreign_rows_are_not_counted(self):
        server = FakeServer(users=[{"username": "foreign-old"}, {"username": "tester"}])
        summary = runner.run_mode(make_plan(), "read-only", transport=server)
        self.assertEqual(summary["status"], "pass")
        self.assertEqual(summary["ignored"], 0)

    def test_dl127_owned_loss_fails(self):
        server = FakeServer(refs=[{"path": "/", "ref_name": "refs/heads/dltest-keep"}])
        before = ro.capture_snapshot(make_plan(), server)
        server.refs.clear()
        after = ro.capture_snapshot(make_plan(), server)
        with self.assertRaises(AssertionError):
            ro.reconcile_scope(before, after, "dltest-")

    def test_dl127_refs_and_tombstones_use_the_scope_snapshot(self):
        server = FakeServer(
            refs=[{"path": "/", "ref_name": "refs/heads/main"}],
            tombstones=[{"path": "/", "ref_name": "refs/heads/gone"}],
        )
        summary = runner.run_mode(make_plan(), "read-only", transport=server)
        rows = {row["case"]: row for row in summary["cases"]}
        self.assertEqual(rows["scope.snapshot"]["status"], "pass")
        self.assertEqual(rows["git.refs"]["status"], "pass")
        self.assertEqual(rows["git.tombstones"]["status"], "pass")
        before = ro.capture_snapshot(make_plan(), server)
        server.tombstones.append({"path": "/", "ref_name": "refs/heads/dltest-gone"})
        after = ro.capture_snapshot(make_plan(), server)
        with self.assertRaises(AssertionError):
            ro.reconcile_scope(before, after, "dltest-")

    def test_dl127_page_boundary_does_not_invent_owned_growth(self):
        foreign = [{"path": "/", "ref_name": "refs/heads/f" + str(i)} for i in range(200)]
        owned = {"path": "/", "ref_name": "refs/heads/dltest-old"}
        server = FakeServer(pages=[
            {"items": foreign, "next": "1"},
            {"items": [owned], "complete": True},
        ])
        before = ro.capture_snapshot(make_plan(), server)
        self.assertEqual(before["refs"]["count"], 201)
        server.pages = [
            {"items": foreign[1:], "next": "1"},
            {"items": [foreign[0], owned], "complete": True},
        ]
        after = ro.capture_snapshot(make_plan(), server)
        self.assertEqual(ro.reconcile_scope(before, after, "dltest-"), 0)
        server.pages = [
            {"items": foreign, "next": "1"},
            {"items": [owned, {"path": "/", "ref_name": "refs/heads/dltest-new"}], "complete": True},
        ]
        grown = ro.capture_snapshot(make_plan(), server)
        with self.assertRaises(AssertionError):
            ro.reconcile_scope(before, grown, "dltest-")

    def test_dl127_id_only_rows_are_incomplete(self):
        for kind in ("users", "repos"):
            server = FakeServer()
            before = ro.capture_snapshot(make_plan(), server)
            after = ro.capture_snapshot(make_plan(), server)
            row = {"id": "dltest-new"}
            after[kind]["rows"].append(row)
            with self.assertRaises(ro.ProbeError):
                ro.reconcile_scope(before, after, "dltest-")
            snapshot = server.snapshot()
            snapshot[kind] = [row]
            server.snapshot = lambda: snapshot
            with self.assertRaises(ro.ProbeError):
                ro.capture_snapshot(make_plan(), server)

    def test_dl127_missing_items_is_inconclusive(self):
        server = FakeServer()
        server.snapshot = lambda: {"complete": True, "refs": {"pages": [{"next": None}]},
                                   "tombstones": [], "users": [], "repos": []}
        with self.assertRaises(ro.ProbeError) as raised:
            ro.capture_snapshot(make_plan(), server)
        self.assertEqual(raised.exception.code, "LISTING_INCOMPLETE")

    def test_dl127_reused_storage_cannot_hide_an_owned_addition(self):
        users = []
        refs = []

        def snapshot():
            return {
                "complete": True,
                "users": users,
                "refs": refs,
                "tombstones": [],
                "repos": [],
            }

        plan = make_plan()
        plan["snapshot"] = snapshot
        baseline = ro.before_run(plan)
        users.append({"username": "dltest-leak"})
        with self.assertRaises(AssertionError):
            ro.after_run(plan, None, baseline)
        row = {"username": "tester"}
        users[:] = [row]
        refs[:] = []
        baseline = ro.before_run(plan)
        row["username"] = "dltest-rewritten"
        with self.assertRaises(AssertionError):
            ro.after_run(plan, None, baseline)

    def test_dl127_incidental_substrings_stay_foreign(self):
        before = {
            "refs": {"rows": []},
            "tombstones": {"rows": []},
            "users": {"rows": []},
            "repos": {"rows": []},
        }
        after = {
            "refs": {"rows": [{"path": "/other", "ref_name": "refs/heads/fix-dltest-parser",
                               "description": "mentions dltest-marker"}]},
            "tombstones": {"rows": []},
            "users": {"rows": [{"username": "notdltest-wiki", "note": "dltest-note"}]},
            "repos": {"rows": [{"repo_path": "/team/notdltest-wiki", "owner": "dltest-abc"}]},
        }
        self.assertEqual(ro.reconcile_scope(before, after, "dltest-"), 3)
        self.assertFalse(ro.is_owned("repos", {"repo_path": "/x", "owner": "dltest-abc"}, "dltest-"))
        self.assertTrue(ro.is_owned("users", {"username": "dltest-abc"}, "dltest-"))
        self.assertTrue(ro.is_owned("refs", {"path": "/p", "ref_name": "refs/heads/dltest-keep"}, "dltest-"))
        self.assertTrue(ro.is_owned("repos", {"repo_path": "/other-app"}, "other-"))
        self.assertFalse(ro.is_owned("repos", {"repo_path": "/dltest-app"}, "other-"))
        plan = make_plan()
        plan["scope_prefix"] = ""
        with self.assertRaises(ro.ProbeError) as raised:
            ro.scope_prefix_of(plan)
        self.assertEqual(raised.exception.code, "SCOPE_PREFIX_REQUIRED")

    def test_dl127_duplicate_identities_are_not_a_pass(self):
        owned = {"path": "/project", "ref_name": "refs/heads/dltest-keep"}
        before = {
            "refs": {"rows": [dict(owned)]},
            "tombstones": {"rows": []},
            "users": {"rows": []},
            "repos": {"rows": []},
        }
        after = {
            "refs": {"rows": [dict(owned), dict(owned)]},
            "tombstones": {"rows": []},
            "users": {"rows": []},
            "repos": {"rows": []},
        }
        with self.assertRaises(AssertionError):
            ro.reconcile_scope(before, after, "dltest-")
        server = FakeServer(pages=[
            {"items": [dict(owned)], "next": "1"},
            {"items": [dict(owned)], "complete": True},
        ])
        with self.assertRaises(ro.ProbeError) as raised:
            ro.capture_snapshot(make_plan(), server)
        self.assertEqual(raised.exception.code, "LISTING_INCOMPLETE")

    def test_dl127_each_case_window_ignores_foreign_growth_and_fails_owned_growth(self):
        class Growing:
            def __init__(self, owned=False):
                self.calls = 0
                self.owned = owned
                self.requests = []

            def snapshot(self):
                self.calls += 1
                foreign = {
                    "refs": [{"path": "/other", "ref_name": "refs/heads/fix-dltest-%d" % self.calls}],
                    "tombstones": [{"path": "/other", "ref_name": "refs/tags/fix-dltest-%d" % self.calls}],
                    "users": [{"username": "foreign-%d" % self.calls}],
                    "repos": [{"repo_path": "/team/notdltest-%d" % self.calls}],
                }
                if self.owned and self.calls % 2 == 0:
                    foreign["refs"].append({"path": "/project", "ref_name": "refs/heads/dltest-leak"})
                    foreign["tombstones"].append({"path": "/project", "ref_name": "refs/heads/dltest-gone"})
                    foreign["users"].append({"username": "dltest-leak"})
                    foreign["repos"].append({"repo_path": "/dltest-app"})
                document = {"complete": True}
                document.update(foreign)
                return document

            def __call__(self, method, url, headers, body):
                self.requests.append((method, url))
                path = url.split("://", 1)[-1]
                path = "/" + path.split("/", 1)[1] if "/" in path else path
                if path == "/api/v1/status":
                    return {"status": 200, "body": json.dumps("http ready").encode()}
                if path.endswith("/info/refs?service=git-upload-pack"):
                    return {"status": 200, "body": advertisement()}
                return {"status": 404, "body": b"{}"}

        plan = make_plan()
        foreign = Growing(False)
        ro._case_git_refs(plan, foreign)
        ro._case_git_tombstones(plan, foreign)
        ro._case_user_delta(plan, foreign)
        ignored = ro._case_scope_snapshot(plan, foreign)
        self.assertGreater(ignored["ignored"], 0)
        owned = Growing(True)
        owned_plan = make_plan()
        for case in (ro._case_git_refs, ro._case_git_tombstones, ro._case_user_delta, ro._case_scope_snapshot):
            with self.assertRaises(AssertionError):
                case(owned_plan, owned)

    def test_dl127_owned_tag_and_path_refs_are_in_scope(self):
        self.assertTrue(ro.is_owned("refs", {"path": "/other", "ref_name": "refs/tags/dltest-keep"}, "dltest-"))
        self.assertTrue(ro.is_owned("tombstones", {"path": "/other", "ref_name": "refs/tags/dltest-gone"}, "dltest-"))
        self.assertTrue(ro.is_owned("refs", {"path": "/dltest-app", "ref_name": "refs/heads/main"}, "dltest-"))
        self.assertTrue(ro.is_owned("tombstones", {"path": "/dltest-app", "ref_name": "refs/heads/main"}, "dltest-"))
        before = {
            "refs": {"rows": []},
            "tombstones": {"rows": []},
            "users": {"rows": []},
            "repos": {"rows": []},
        }
        after = {
            "refs": {"rows": [{"path": "/dltest-app", "ref_name": "refs/heads/main"}]},
            "tombstones": {"rows": [{"path": "/other", "ref_name": "refs/tags/dltest-gone"}]},
            "users": {"rows": []},
            "repos": {"rows": []},
        }
        with self.assertRaises(AssertionError):
            ro.reconcile_scope(before, after, "dltest-")

    def test_dl127_narrower_scope_prefix_is_honored_by_the_run(self):
        plan = make_plan()
        plan["scope_prefix"] = "dltest-run-"
        server = FakeServer(users=[{"username": "tester"}])
        original = server.snapshot
        grown = {"done": False}

        def grow_shared_namespace():
            if server.requests and not grown["done"]:
                server.users.append({"username": "dltest-other"})
                grown["done"] = True
            return original()

        server.snapshot = grow_shared_namespace
        summary = runner.run_mode(plan, "read-only", transport=server)
        self.assertEqual(summary["status"], "pass")
        self.assertGreaterEqual(summary["ignored"], 1)
        owned = FakeServer(users=[{"username": "tester"}])
        owned_snapshot = owned.snapshot
        owned_grown = {"done": False}

        def grow_narrow_namespace():
            if owned.requests and not owned_grown["done"]:
                owned.users.append({"username": "dltest-run-leak"})
                owned_grown["done"] = True
            return owned_snapshot()

        owned.snapshot = grow_narrow_namespace
        failed = runner.run_mode(plan, "read-only", transport=owned)
        self.assertEqual(failed["status"], "fail")

    def test_dl127_transient_foreign_window_is_counted(self):
        server = FakeServer()
        original = server.snapshot
        after_git = {"n": 0}

        def snapshot():
            document = original()
            if server.git_calls >= 1:
                after_git["n"] += 1
                # The shared Git pair consumes the first post-advertisement
                # snapshot. The user-delta window then sees this row only on
                # its after sample, so a later snapshot can drop it again.
                if after_git["n"] == 3:
                    document = dict(document)
                    document["users"] = [{"username": "foreign"}]
                    document["users_count"] = 1
            return document

        server.snapshot = snapshot
        summary = runner.run_mode(make_plan(), "read-only", transport=server)
        self.assertEqual(summary["status"], "pass")
        self.assertGreaterEqual(summary["ignored"], 1)

    def test_dl127_production_entry_scopes_foreign_and_owned_rows(self):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                return

            def do_GET(self):
                if self.path == "/api/v1/status":
                    body = b'"http ready"'
                elif self.path == "/api/openapi.json":
                    body = b'{"openapi":"3.0.0","paths":{}}'
                elif self.path.startswith("/info/refs?service=git-upload-pack"):
                    body = advertisement()
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def run_with_growth(username):
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            pg_listener = socket.socket()
            pg_listener.bind(("127.0.0.1", 0))
            pg_listener.listen(16)
            pg_listener.settimeout(0.2)
            stop_pg = threading.Event()

            def _accept_pg():
                while not stop_pg.is_set():
                    try:
                        conn, _addr = pg_listener.accept()
                    except OSError:
                        continue
                    conn.close()

            threading.Thread(target=_accept_pg, daemon=True).start()
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    deploy = Path(tmp) / "deploy"
                    secrets = deploy / "secrets" / "mega2"
                    secrets.mkdir(parents=True)
                    shim = Path(tmp) / "bin"
                    shim.mkdir()
                    count = Path(tmp) / "psql.count"
                    count.write_text("0", encoding="utf-8")
                    (Path(tmp) / "psql.user").write_text(username, encoding="utf-8")
                    psql = shim / "psql"
                    psql.write_text(
                        "#!/usr/bin/env python3\n"
                        "import json, os, sys\n"
                        "root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))\n"
                        "sys.stdin.read()\n"
                        "path = os.path.join(root, 'psql.count')\n"
                        "n = int(open(path, encoding='utf-8').read() or '0') + 1\n"
                        "open(path, 'w', encoding='utf-8').write(str(n))\n"
                        "users = []\n"
                        "if n > 1:\n"
                        "    users = [{'username': open(os.path.join(root, 'psql.user'), encoding='utf-8').read()}]\n"
                        "print(json.dumps({'complete': True, 'repos': [], 'refs': [], 'tombstones': [], 'users': users}))\n",
                        encoding="utf-8",
                    )
                    psql.chmod(0o755)
                    state = {
                        "schema_version": 1,
                        "values": {
                            "deployment.deploy_dir": str(deploy),
                            "deployment.mode": "storage-only",
                            "deployment.platform": "linux",
                            "deployment.project_name": "mega2",
                            "access.scope": "local",
                            "database.mode": "local",
                            "ports.mega2_http": httpd.server_address[1],
                            "ports.postgres": pg_listener.getsockname()[1],
                            "traces.enabled": False,
                        },
                    }
                    (deploy / "deploy-state.json").write_text(json.dumps(state), encoding="utf-8")
                    (secrets / "postgres.env").write_text("POSTGRES_PASSWORD=secret\n", encoding="utf-8")
                    env = {
                        "HOME": tmp,
                        "PATH": str(shim) + os.pathsep + os.environ.get("PATH", ""),
                        "MEGA2_DEPLOY_DIR": str(deploy),
                        "PYTHONDONTWRITEBYTECODE": "1",
                    }
                    out = io.StringIO()
                    code = runner.main(["--json"], stdout=out, environ=env)
                    return code, json.loads(out.getvalue())
            finally:
                stop_pg.set()
                httpd.shutdown()
                httpd.server_close()
                pg_listener.close()

        foreign_code, foreign_payload = run_with_growth("foreign-live")
        self.assertEqual(foreign_code, 0, foreign_payload)
        self.assertEqual(foreign_payload["status"], "pass")
        self.assertEqual(foreign_payload["ignored"], 1)
        owned_code, owned_payload = run_with_growth("dltest-leak")
        self.assertEqual(owned_code, 1, owned_payload)
        self.assertEqual(owned_payload["status"], "fail")

    def test_dl127_transient_owned_tombstone_after_advertisement_fails(self):
        server = FakeServer()
        original = server.snapshot
        seen = []

        def snapshot():
            doc = original()
            if server.git_calls and not seen:
                seen.append(True)
                doc["tombstones"] = [{"path": "/", "ref_name": "refs/heads/dltest-gone"}]
                doc["tombstones_count"] = 1
            return doc

        server.snapshot = snapshot
        result = runner.run_mode(make_plan(), "read-only", transport=server)
        self.assertTrue(seen)
        self.assertEqual(server.git_calls, 1)
        self.assertEqual(result["status"], "fail")
        rows = {row["case"]: row for row in result["cases"]}
        self.assertEqual(rows["git.tombstones"]["status"], "fail")

    def test_dl127_transient_foreign_tombstone_after_advertisement_is_ignored(self):
        server = FakeServer()
        original = server.snapshot
        seen = []

        def snapshot():
            doc = original()
            if server.git_calls and not seen:
                seen.append(True)
                doc["tombstones"] = [{"path": "/other", "ref_name": "refs/heads/foreign-gone"}]
                doc["tombstones_count"] = 1
            return doc

        server.snapshot = snapshot
        result = runner.run_mode(make_plan(), "read-only", transport=server)
        self.assertTrue(seen)
        self.assertEqual(server.git_calls, 1)
        self.assertEqual(result["status"], "pass")
        self.assertGreaterEqual(result["ignored"], 1)

    def test_dl127_unidentified_rows_are_listing_incomplete(self):
        server = FakeServer()
        before = ro.capture_snapshot(make_plan(), server)
        server.users.append({})
        with self.assertRaises(ro.ProbeError) as raised:
            ro.capture_snapshot(make_plan(), server)
        self.assertEqual(raised.exception.code, "LISTING_INCOMPLETE")
        self.assertEqual(before["users"]["count"], 0)
        baseline = FakeServer(users=[{}])
        summary = runner.run_mode(make_plan(), "read-only", transport=baseline)
        self.assertEqual(summary["status"], "fail")
        self.assertEqual(baseline.requests, [])
        self.assertIn("LISTING_INCOMPLETE", summary["cases"][0]["detail"])
        live = FakeServer()
        original = live.snapshot
        grown = {"done": False}

        def after_http():
            document = original()
            if live.requests and not grown["done"]:
                document = dict(document)
                document["users"] = [{}]
                document["users_count"] = 1
                grown["done"] = True
            return document

        live.snapshot = after_http
        failed = runner.run_mode(make_plan(), "read-only", transport=live)
        self.assertEqual(failed["status"], "fail")
        self.assertTrue(any("LISTING_INCOMPLETE" in (row.get("detail") or "") for row in failed["cases"]))

    def test_dl127_nested_owned_path_is_in_scope(self):
        self.assertTrue(ro.is_owned("repos", {"repo_path": "/team/dltest-app"}, "dltest-"))
        self.assertTrue(ro.is_owned("refs", {"path": "/team/dltest-app", "ref_name": "refs/heads/main"}, "dltest-"))
        self.assertFalse(ro.is_owned("refs", {"path": "/other", "ref_name": "refs/cl/dltest-x"}, "dltest-"))
        before = {
            "refs": {"rows": []},
            "tombstones": {"rows": []},
            "users": {"rows": []},
            "repos": {"rows": []},
        }
        after = {
            "refs": {"rows": []},
            "tombstones": {"rows": []},
            "users": {"rows": []},
            "repos": {"rows": [{"repo_path": "/team/dltest-app"}]},
        }
        with self.assertRaises(AssertionError):
            ro.reconcile_scope(before, after, "dltest-")

    def test_dl127_failed_window_keeps_transient_ignored_count(self):
        server = FakeServer()
        original = server.snapshot
        phase = {"after_git": 0}

        def snapshot():
            document = dict(original())
            if server.git_calls:
                phase["after_git"] += 1
                if phase["after_git"] == 3:
                    document["users"] = [{"username": "foreign-transient"}]
                    document["users_count"] = 1
                elif phase["after_git"] >= 4:
                    document["users"] = [{"username": "dltest-leak"}]
                    document["users_count"] = 1
            return document

        server.snapshot = snapshot
        summary = runner.run_mode(make_plan(), "read-only", transport=server)
        self.assertEqual(summary["status"], "fail")
        self.assertGreaterEqual(summary["ignored"], 1)

    def test_dl127_live_cli_honors_configured_prefix(self):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                return

            def do_GET(self):
                if self.path == "/api/v1/status":
                    body = b'"http ready"'
                elif self.path == "/api/openapi.json":
                    body = b'{"openapi":"3.0.0","paths":{}}'
                elif self.path.startswith("/info/refs?service=git-upload-pack"):
                    body = advertisement()
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def run_prefix(prefix, username):
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            pg_listener = socket.socket()
            pg_listener.bind(("127.0.0.1", 0))
            pg_listener.listen(16)
            pg_listener.settimeout(0.2)
            stop_pg = threading.Event()

            def _accept_pg():
                while not stop_pg.is_set():
                    try:
                        conn, _addr = pg_listener.accept()
                    except OSError:
                        continue
                    conn.close()

            threading.Thread(target=_accept_pg, daemon=True).start()
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    deploy = Path(tmp) / "deploy"
                    secrets = deploy / "secrets" / "mega2"
                    secrets.mkdir(parents=True)
                    shim = Path(tmp) / "bin"
                    shim.mkdir()
                    count = Path(tmp) / "psql.count"
                    count.write_text("0", encoding="utf-8")
                    (Path(tmp) / "psql.user").write_text(username, encoding="utf-8")
                    psql = shim / "psql"
                    psql.write_text(
                        "#!/usr/bin/env python3\n"
                        "import json, os, sys\n"
                        "root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))\n"
                        "sys.stdin.read()\n"
                        "path = os.path.join(root, 'psql.count')\n"
                        "n = int(open(path, encoding='utf-8').read() or '0') + 1\n"
                        "open(path, 'w', encoding='utf-8').write(str(n))\n"
                        "users = []\n"
                        "if n > 1:\n"
                        "    users = [{'username': open(os.path.join(root, 'psql.user'), encoding='utf-8').read()}]\n"
                        "print(json.dumps({'complete': True, 'repos': [], 'refs': [], 'tombstones': [], 'users': users}))\n",
                        encoding="utf-8",
                    )
                    psql.chmod(0o755)
                    state = {
                        "schema_version": 1,
                        "values": {
                            "deployment.deploy_dir": str(deploy),
                            "deployment.mode": "storage-only",
                            "deployment.platform": "linux",
                            "deployment.project_name": "mega2",
                            "access.scope": "local",
                            "database.mode": "local",
                            "ports.mega2_http": httpd.server_address[1],
                            "ports.postgres": pg_listener.getsockname()[1],
                            "traces.enabled": False,
                        },
                    }
                    (deploy / "deploy-state.json").write_text(json.dumps(state), encoding="utf-8")
                    (secrets / "postgres.env").write_text("POSTGRES_PASSWORD=secret\n", encoding="utf-8")
                    env = {
                        "HOME": tmp,
                        "PATH": str(shim) + os.pathsep + os.environ.get("PATH", ""),
                        "MEGA2_DEPLOY_DIR": str(deploy),
                        "PYTHONDONTWRITEBYTECODE": "1",
                    }
                    out = io.StringIO()
                    document = {
                        "mode": "storage-only",
                        "targets": {"core": "http://127.0.0.1:%d" % httpd.server_address[1]},
                        "test_scope": {"prefix": prefix},
                    }
                    code = runner.main(["--json"], stdin=io.StringIO(json.dumps(document)), stdout=out, environ=env)
                    return code, json.loads(out.getvalue())
            finally:
                stop_pg.set()
                httpd.shutdown()
                httpd.server_close()
                pg_listener.close()

        foreign_code, foreign_payload = run_prefix("dltest-run-", "dltest-other")
        self.assertEqual(foreign_code, 0, foreign_payload)
        self.assertEqual(foreign_payload["status"], "pass")
        self.assertGreaterEqual(foreign_payload["ignored"], 1)
        owned_code, owned_payload = run_prefix("dltest-run-", "dltest-run-leak")
        self.assertEqual(owned_code, 1, owned_payload)
        self.assertEqual(owned_payload["status"], "fail")
        out = io.StringIO()
        code = runner.main(
            ["--json"],
            stdin=io.StringIO(json.dumps({"test_scope": {"prefix": ""}})),
            stdout=out,
        )
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out.getvalue())["error"]["code"], "INVALID_TEST_SCOPE")


if __name__ == "__main__":
    unittest.main()
