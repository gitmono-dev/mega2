import ast
import io
import json
import os
import socket
import ssl
import subprocess
import tempfile
import threading
import unittest
from unittest import mock
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS / "deploy_local" / "py"))
import test_readonly as ro
import test_runner as runner
sys.path.insert(0, str(SCRIPTS))
from deploy_local.py import tls_gateway as tls
from deploy_local.py import app
sys.path.insert(0, str(ROOT / "scripts" / "tests"))
from test_postdeploy_readonly import FakeServer


OBJECT_CONF = """
server {
    listen 8443 ssl;
    proxy_set_header Host $http_host;
    if ($host != gw.example.test) { return 421; }
    location ~* ^/api/internal(?:/|$) { return 404; }
    location / { proxy_pass http://127.0.0.1:7001; }
}
server {
    listen 10443 ssl;
    proxy_set_header Host $http_host;
    if ($host != gw.example.test) { return 421; }
    location = /_mega_gateway_health { proxy_pass http://127.0.0.1:9000/health; }
    location / { return 404; }
}
"""

WRONG_OBJECT_CONF = """
server {
    listen 8443 ssl;
    proxy_set_header Host $http_host;
    location / { proxy_pass http://127.0.0.1:7001; }
}
server {
    listen 10443 ssl;
    proxy_set_header Host broken;
    location = /_mega_gateway_health { proxy_pass http://127.0.0.1:9000/health; }
    location / { return 404; }
}
"""


class Gateway:
    """Scripted gateway with distinct Web and object ports and upstream records."""

    def __init__(self, host="gw.example.test", web_port=8443, object_port=10443,
                 accept_unlisted=False, health=200, internal=404, plaintext=400,
                 web_up=True, upstream_host=None, plaintext_count=0,
                 san_error="hostname-mismatch", live_shaped=False, root_status=302,
                 health_path_status=200, system_error="certificate-verify-failed"):
        self.host = host
        self.web_port = int(web_port)
        self.object_port = int(object_port)
        self.accept_unlisted = accept_unlisted
        self.health = health
        self.internal = internal
        self.plaintext = plaintext
        self.web_up = web_up
        self.upstream_host = upstream_host
        self.plaintext_count = plaintext_count
        self.san_error = san_error
        self.live_shaped = live_shaped
        self.root_status = root_status
        self.health_path_status = health_path_status
        self.system_error = system_error
        self.calls = []

    def __call__(self, host, port, options):
        port = int(port)
        self.calls.append({"host": host, "port": port, "options": dict(options)})
        sent = options.get("host_header")
        recorded = self.upstream_host if self.upstream_host is not None else sent
        payload = {}
        if not self.live_shaped:
            payload["upstream_host"] = recorded
            payload["upstream_plaintext_count"] = self.plaintext_count
        if not options.get("tls", True):
            row = {
                "verified": False,
                "status": self.plaintext,
                "error": "",
            }
            if not self.live_shaped:
                row["upstream_plaintext_count"] = self.plaintext_count
            return row
        if port == self.web_port and not self.web_up:
            return {"verified": False, "status": None, "error": "connect:ConnectionRefusedError"}
        name = options.get("server_hostname")
        if name != self.host and not self.accept_unlisted:
            return {"verified": False, "status": None, "error": self.san_error}
        if not options.get("ca_file"):
            return {"verified": False, "status": None, "error": self.system_error}
        if sent not in (self.host, self.host + ":" + str(port)):
            row = {"verified": True, "status": 421, "error": ""}
            row.update(payload)
            return row
        path = options.get("path")
        if path == tls.GATEWAY_INTERNAL_PATH:
            status = self.internal if port == self.web_port else 404
            row = {"verified": True, "status": status, "error": ""}
            row.update(payload)
            return row
        if path == tls.GATEWAY_HEALTH_PATH:
            status = self.health if port == self.object_port else 404
            row = {"verified": True, "status": status, "error": ""}
            row.update(payload)
            return row
        if path == tls.GATEWAY_WEB_PATH:
            row = {"verified": True, "status": self.health_path_status, "error": ""}
            row.update(payload)
            return row
        row = {"verified": True, "status": self.root_status, "error": ""}
        row.update(payload)
        return row


class Combo:
    """Core HTTP double plus a separate TLS connector."""

    def __init__(self, gateway=None):
        self.http = FakeServer()
        self.gateway = gateway or Gateway()
        self.tls_connector = self.gateway
        self.requests = self.http.requests

    def snapshot(self):
        return self.http.snapshot()

    def __call__(self, method, url, headers, body):
        return self.http(method, url, headers, body)


def make_plan(access="external", mode="megaui", ca_file="/tmp/mega-ca.crt", host="gw.example.test",
              gateway_config=None):
    targets = {
        "core": "http://127.0.0.1:9000",
        "gateway_host": "127.0.0.1",
        "gateway_sni": host,
        "gateway_host_header": host,
        "gateway_web": "8443",
        "gateway_object": "10443",
        "gateway_https": "8443",
    }
    if gateway_config:
        targets["gateway_config"] = gateway_config
    document = {
        "mode": mode,
        "access": access,
        "features": {"traces": False},
        "targets": targets,
        "project": "project",
    }
    if ca_file:
        document["ca_file"] = ca_file
    return runner.plan_from_config(document)


def _openssl(*args):
    ran = subprocess.run(["openssl", *args], capture_output=True, text=True)
    if ran.returncode:
        raise AssertionError(ran.stderr or ran.stdout)
    return ran.stdout


def _write_conf(tmp, text=OBJECT_CONF):
    path = Path(tmp) / "default.conf"
    path.write_text(text, encoding="utf-8")
    return str(path)


class ExternalTlsTests(unittest.TestCase):
    def test_dl30_private_ca_and_system_trust(self):
        gateway = Gateway()
        ro._case_external_trust(make_plan(), gateway)
        self.assertTrue(any(call["options"].get("ca_file") for call in gateway.calls))
        self.assertTrue(any(call["options"].get("path") == tls.GATEWAY_WEB_PATH for call in gateway.calls))

        def public_system(host, port, options):
            self.assertFalse(options.get("ca_file"))
            status = 302 if options.get("path") == "/" else 200
            return {"verified": True, "status": status, "error": ""}

        ro._case_external_trust(make_plan(ca_file=None), public_system)
        with self.assertRaises(AssertionError):
            ro._case_external_trust(make_plan(ca_file=None), Gateway())

        def redirect_root(host, port, options):
            if options.get("path") == "/":
                return {"verified": True, "status": 302, "error": ""}
            return {"verified": True, "status": 200, "error": ""}

        ro._case_external_trust(make_plan(), redirect_root)

    def test_dl30_strict_san_rejects_unlisted_hostname(self):
        gateway = Gateway()
        ro._case_external_san(make_plan(), gateway)
        san_calls = [call for call in gateway.calls if call["options"].get("server_hostname") == "unlisted.invalid"]
        self.assertEqual(len(san_calls), 1)
        with self.assertRaises(AssertionError):
            ro._case_external_san(make_plan(), Gateway(accept_unlisted=True))
        with self.assertRaises(AssertionError):
            ro._case_external_san(make_plan(), Gateway(san_error="connect:TimeoutError"))
        with self.assertRaises(AssertionError):
            ro._case_external_san(make_plan(), Gateway(san_error="certificate-verify-failed"))

    def test_dl30_wrong_host_header_returns_421(self):
        gateway = Gateway()
        ro._case_external_wrong_host(make_plan(), gateway)
        wrong = [call for call in gateway.calls if call["options"].get("host_header") == "wrong-host.invalid"]
        self.assertEqual(len(wrong), 1)
        self.assertEqual(wrong[0]["port"], 8443)

        def no_filter(host, port, options):
            result = gateway(host, port, dict(options, host_header=gateway.host + ":" + str(port)))
            return result

        with self.assertRaises(AssertionError):
            ro._case_external_wrong_host(make_plan(), no_filter)

    def test_dl30_internal_404_and_storage_only_skip(self):
        gateway = Gateway()
        ro._case_external_internal(make_plan(mode="megaui"), gateway)
        self.assertEqual(gateway.calls[-1]["port"], 8443)
        with self.assertRaises(AssertionError):
            ro._case_external_internal(make_plan(mode="megaui"), Gateway(internal=200))
        with self.assertRaises(AssertionError):
            ro._case_external_internal(make_plan(mode="megaui"), Gateway(web_up=False))
        entries = {entry.case: entry for entry in ro.cases(make_plan(mode="storage-only"))}
        self.assertEqual(entries["external.internal_boundary"].skip_reason, ro.EXTERNAL_WEB_SKIP_REASON)
        for name in ("external.tls.trust", "external.tls.san", "external.object_gateway", "external.plaintext"):
            self.assertEqual(entries[name].skip_reason, "")
        summary = runner.run_mode(make_plan(mode="storage-only"), "read-only", transport=Combo())
        rows = {row["case"]: row for row in summary["cases"]}
        self.assertEqual(rows["external.internal_boundary"]["status"], "skip")
        self.assertEqual(rows["external.object_gateway"]["status"], "pass")
        self.assertEqual(summary["counts"]["fail"], 0)

    def test_dl30_object_gateway_health_and_host_passthrough(self):
        gateway = Gateway()
        ro._case_external_objects(make_plan(), gateway)
        self.assertEqual(gateway.calls[-1]["port"], 10443)
        self.assertEqual(gateway.calls[-1]["options"]["path"], tls.GATEWAY_HEALTH_PATH)
        self.assertTrue(gateway.calls[-1]["options"]["host_header"].endswith(":10443"))
        with self.assertRaises(AssertionError):
            ro._case_external_objects(make_plan(), Gateway(health=502))
        with self.assertRaises(AssertionError):
            ro._case_external_objects(make_plan(), Gateway(upstream_host="other.example:10443"))
        ro._case_external_objects(make_plan(), Gateway(web_up=False, health=200))
        with self.assertRaises(AssertionError):
            ro._case_external_internal(make_plan(), Gateway(web_up=False))

    def test_dl30_live_shaped_object_result_uses_active_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            conf = _write_conf(tmp)
            plan = make_plan(gateway_config=conf)
            live = Gateway(live_shaped=True)
            ro._case_external_objects(plan, live)
            self.assertEqual(live.calls[-1]["options"]["path"], tls.GATEWAY_HEALTH_PATH)
            with self.assertRaises(AssertionError):
                ro._case_external_objects(make_plan(gateway_config=_write_conf(tmp, WRONG_OBJECT_CONF)), live)
            with self.assertRaises(AssertionError) as raised:
                ro._case_external_objects(make_plan(), Gateway(live_shaped=True))
            self.assertIn("HOST_EVIDENCE_MISSING", str(raised.exception))

    def test_dl30_default_plaintext_wire_observation(self):
        for evidence, failure in ((":0", None), (":1", "reached"), (None, "not observed"),
                                  ("stale", "not observed"), ("duplicate", "not observed")):
            with self.subTest(evidence=evidence), mock.patch.object(socket, "create_connection") as connect:
                sock = connect.return_value

                def reply(request):
                    probe = request.split(b"X-Mega-Probe: ")[1].split(b"\r\n")[0]
                    self.assertRegex(probe.decode(), r"^[0-9a-f]{32}$")
                    header = b"X-Mega-Upstream: " + probe
                    fields = {None: b"", "stale": b"X-Mega-Upstream: wrong:0\r\n",
                              "duplicate": (header + b":0\r\n") * 2}
                    wire = fields.get(evidence, header + str(evidence).encode() + b"\r\n")
                    sock.recv.side_effect = [b"HTTP/1.1 400 Bad Request\r\n", wire + b"\r\n"]

                sock.sendall.side_effect = reply
                if failure:
                    with self.assertRaisesRegex(AssertionError, failure):
                        ro._case_external_plaintext(make_plan(), None)
                else:
                    self.assertEqual(ro._case_external_plaintext(make_plan(), None), "verified-zero")

    def test_dl30_plaintext_to_tls_port_is_400(self):
        gateway = Gateway()
        ro._case_external_plaintext(make_plan(), gateway)
        plaintext_calls = [call for call in gateway.calls if call["options"].get("tls") is False]
        self.assertEqual(len(plaintext_calls), 1)
        with self.assertRaises(AssertionError):
            ro._case_external_plaintext(make_plan(), Gateway(plaintext=497))
        with self.assertRaises(AssertionError):
            ro._case_external_plaintext(make_plan(), Gateway(plaintext_count=1))
        live = Gateway(live_shaped=True)
        summary = runner.run_mode(make_plan(), "read-only", transport=Combo(live))
        row = next(item for item in summary["cases"] if item["case"] == "external.plaintext")
        self.assertEqual(row["status"], "fail")
        self.assertIn("not observed", row["detail"])
        for invalid in (False, 0.5, "0", None):
            with self.assertRaises(AssertionError):
                ro._case_external_plaintext(make_plan(), Gateway(plaintext_count=invalid))
        plan = make_plan()
        plan["require_upstream_count"] = True
        with self.assertRaises(AssertionError):
            ro._case_external_plaintext(plan, live)

    def test_dl30_access_local_skips_external_cases(self):
        entries = ro.cases(make_plan(access="local"))
        external = [entry for entry in entries if entry.case.startswith("external.")]
        self.assertEqual(len(external), len(ro.EXTERNAL_SPECS))
        for entry in external:
            self.assertEqual(entry.skip_reason, ro.EXTERNAL_SKIP_REASON)
        summary = runner.run_mode(make_plan(access="local"), "read-only", transport=FakeServer())
        rows = {row["case"]: row for row in summary["cases"]}
        for entry in external:
            self.assertEqual(rows[entry.case]["status"], "skip")
            self.assertEqual(rows[entry.case]["reason"], ro.EXTERNAL_SKIP_REASON)
        self.assertEqual(summary["counts"]["fail"], 0)

    def test_dl30_external_probe_interface_accepts_target_host(self):
        with tempfile.TemporaryDirectory() as tmp:
            conf = _write_conf(tmp)
            gateway = Gateway(host="edge.example.test")
            probe = tls.external_probe(
                "edge.example.test", 8443, ca_file="/tmp/ca.crt", sni="edge.example.test",
                host_header="edge.example.test", connector=gateway, web_port=8443, object_port=10443,
                gateway_config=conf,
            )
            self.assertEqual(probe["target"], "edge.example.test")
            self.assertEqual(probe["web_port"], 8443)
            self.assertEqual(probe["object_port"], 10443)
            ports = {call["port"] for call in gateway.calls}
            self.assertEqual(ports, {8443, 10443})
            verdict = tls.check_external_probe(probe)
            self.assertTrue(verdict["trust_ok"])
            self.assertTrue(verdict["private_ca_accepted"])
            self.assertTrue(verdict["gateway_health_200"])
            self.assertTrue(verdict["internal_404"])
            self.assertTrue(verdict["host_passthrough_ok"])
            failed = tls.external_probe(
                "edge.example.test", 8443, ca_file="/tmp/ca.crt", sni="edge.example.test",
                host_header="edge.example.test",
                connector=Gateway(host="edge.example.test", upstream_host="other.example:10443", plaintext_count=1),
                web_port=8443, object_port=10443, gateway_config=conf,
            )
            bad = tls.check_external_probe(failed)
            self.assertFalse(bad["host_passthrough_ok"])
            self.assertFalse(bad["plaintext_upstream_ok"])
            with self.assertRaises(ro.ProbeError) as raised:
                ro.gateway_target(runner.plan_from_config({"access": "external", "targets": {"core": "http://127.0.0.1:9"}}))
            self.assertEqual(raised.exception.code, "GATEWAY_HOST_REQUIRED")

    def test_dl30_storage_only_probe_makes_zero_web_connections(self):
        gateway = Gateway()
        probe = tls.external_probe(
            "127.0.0.1", 10443, ca_file="/tmp/ca.crt", sni="gw.example.test",
            host_header="gw.example.test", connector=gateway, web_port=8443, object_port=10443,
            mode="storage-only",
        )
        ports = {call["port"] for call in gateway.calls}
        self.assertEqual(ports, {10443})
        self.assertNotIn("internal", probe["results"])
        parsed = tls._parse_external_args(
            ["127.0.0.1", "10443", "/tmp/ca.crt", "--mode", "storage-only", "--object-port", "10443"]
        )
        self.assertEqual(parsed[7], "storage-only")

    def test_dl30_saved_state_supplies_gateway_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            deploy = Path(tmp) / "deploy"
            deploy.mkdir()
            project = "mega2"
            root = deploy / "secrets" / project
            (root / "ca").mkdir(parents=True)
            active = root / "gateway-rel1"
            stale = root / "gateway-ffstale"
            active.mkdir()
            stale.mkdir()
            ca = root / "ca" / "ca.crt"
            ca.write_text("ca\n", encoding="utf-8")
            conf = active / "default.conf"
            conf.write_text(OBJECT_CONF, encoding="utf-8")
            (stale / "default.conf").write_text(WRONG_OBJECT_CONF, encoding="utf-8")
            (root / "tls-releases" / "rel1").mkdir(parents=True)
            (root / "tls-releases" / "rel1" / "default.conf").write_text("stale-tls\n", encoding="utf-8")
            overlay = {
                "services": {
                    "nginx": {
                        "volumes": [
                            {"source": str(conf), "target": "/etc/nginx/conf.d/default.conf"},
                        ]
                    }
                }
            }
            (root / "deploy-local.compose.yml").write_text(json.dumps(overlay), encoding="utf-8")
            state = {
                "schema_version": 1,
                "values": {
                    "deployment.deploy_dir": str(deploy),
                    "deployment.project_name": project,
                    "deployment.mode": "storage-only",
                    "deployment.platform": "linux",
                    "access.scope": "external",
                    "access.domain": "gw.example.test",
                    "access.bind_ip": "127.0.0.1",
                    "ports.gateway_web": 8443,
                    "ports.gateway_object": 10443,
                    "tls.mode": "auto-ca",
                },
            }
            (deploy / "deploy-state.json").write_text(json.dumps(state), encoding="utf-8")
            previous = {key: os.environ.get(key) for key in ("MEGA2_DEPLOY_DIR", "HOME", "AUTHORITY_ROOT")}
            os.environ["MEGA2_DEPLOY_DIR"] = str(deploy)
            os.environ["HOME"] = tmp
            os.environ.pop("AUTHORITY_ROOT", None)
            try:
                plan = runner.plan_from_config({
                    "mode": "megaui",
                    "access": "external",
                    "features": {"traces": False},
                    "targets": {"core": "http://127.0.0.1:9000"},
                    "project": project,
                })
                target = ro.resolve_gateway(plan)
                explicit = runner.plan_from_config({
                    "mode": "megaui",
                    "access": "external",
                    "features": {"traces": False},
                    "ca_file": str(ca),
                    "targets": {
                        "core": "http://127.0.0.1:9000",
                        "gateway_host": "127.0.0.1",
                        "gateway_sni": "gw.example.test",
                        "gateway_web": "8443",
                        "gateway_object": "10443",
                    },
                    "project": project,
                })
                explicit_target = ro.resolve_gateway(explicit)
            finally:
                for key, value in previous.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value
            self.assertEqual(target["host"], "127.0.0.1")
            self.assertEqual(target["sni"], "gw.example.test")
            self.assertEqual(target["web_port"], 8443)
            self.assertEqual(target["object_port"], 10443)
            self.assertEqual(target["ca_file"], str(ca))
            self.assertEqual(target["gateway_config"], str(conf))
            self.assertEqual(explicit_target["gateway_config"], str(conf))

    def test_dl30_http_transport_is_not_used_as_tls_connector(self):
        summary = runner.run_mode(make_plan(access="local"), "read-only", transport=FakeServer())
        self.assertEqual(summary["status"], "pass")
        combo = Combo()
        summary = runner.run_mode(make_plan(), "read-only", transport=combo)
        self.assertEqual(summary["status"], "pass", summary)
        self.assertTrue(combo.gateway.calls)

    def test_dl30_gateway_helpers_parse_status_and_request(self):
        self.assertEqual(tls.parse_status("HTTP/1.1 421 Misdirected Request"), 421)
        self.assertIsNone(tls.parse_status("not-http"))
        request = tls.http_request_text(tls.GATEWAY_HEALTH_PATH, "gw.example.test:10443")
        self.assertIn("Host: gw.example.test:10443", request)
        context = tls.strict_context()
        self.assertEqual(context.verify_mode.name, "CERT_REQUIRED")
        self.assertTrue(context.check_hostname)
        self.assertFalse(context.hostname_checks_common_name)
        self.assertGreaterEqual(context.minimum_version, ssl.TLSVersion.TLSv1_2)
        source = (ROOT / "scripts/deploy_local/py/tls_gateway.py").read_text(encoding="utf-8")
        self.assertNotIn("def _check_ca", source)
        self.assertNotIn("def _new_key", source)
        self.assertLess(source.index("def external_probe"), source.index('if __name__ == "__main__"'))
        self.assertIn("authorityKeyIdentifier=keyid,issuer", source)
        self.assertIn("_recover_ca_publish_records", source)
        self.assertTrue(tls.object_host_passthrough(OBJECT_CONF))
        self.assertFalse(tls.object_host_passthrough(WRONG_OBJECT_CONF))
        self.assertIn("return 421", tls.object_server_block(OBJECT_CONF))
        web_blocks = [block for block in tls._server_blocks(OBJECT_CONF) if "/api/internal" in block]
        self.assertEqual(len(web_blocks), 1)
        self.assertIn("return 404", web_blocks[0])
        self.assertTrue(hasattr(ro, "scope_prefix_of"))
        self.assertFalse(ro.is_owned("refs", {"name": "refs/heads/fix-dltest-parser"}, "dltest-"))
        self.assertFalse(ro.is_owned("repos", {"repo_path": "/x", "owner": "dltest-abc"}, "dltest-"))
        rendered = (ROOT / "scripts" / "deploy_local" / "py" / "tls_gateway.py").read_text(encoding="utf-8")
        start = rendered.index("def build_gateway_overlay_services")
        body = rendered[start:rendered.index("\ndef custom_gateway_overlay", start)]
        self.assertIn("if ($host != ", body)
        self.assertIn("return 421", body)
        self.assertIn("location ~* ^/api/internal(?:/|$) { return 404; }", body)
        self.assertIn("location = /_mega_gateway_health", body)
        self.assertIn("proxy_set_header Host $http_host;", body)
        object_src = body[body.index("location = /_mega_gateway_health") - 80:]
        self.assertIn("proxy_set_header Host $http_host;", body[:body.index("location = /_mega_gateway_health")])
        self.assertTrue(tls.object_host_passthrough(
            "server {\n    listen 10443 ssl;\n    proxy_set_header Host $http_host;\n"
            "    location = /_mega_gateway_health { proxy_pass http://127.0.0.1:9000/health; }\n}\n"
        ))
        self.assertIn("return 404", object_src)

    def test_dl30_fragmented_status_line_is_read_completely(self):
        left, right = socket.socketpair()
        try:
            def writer():
                right.sendall(b"HTTP/1.1 4")
                right.sendall(b"21 Misdirected Request\r\n")
                right.close()

            thread = threading.Thread(target=writer)
            thread.start()
            status, error = tls.read_http_status(left, timeout=2)
            thread.join()
            self.assertEqual(error, "")
            self.assertEqual(status, 421)
        finally:
            left.close()

    def test_dl30_script_mode_imports_tls_gateway(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "plan.json"
            config.write_text(json.dumps({
                "mode": "megaui",
                "access": "external",
                "features": {"traces": False},
                "ca_file": str(Path(tmp) / "missing-ca.crt"),
                "targets": {
                    "core": "http://127.0.0.1:9",
                    "gateway_host": "127.0.0.1",
                    "gateway_web": "1",
                    "gateway_object": "1",
                    "gateway_sni": "gw.example.test",
                },
                "project": "project",
            }), encoding="utf-8")
            ran = subprocess.run(
                [sys.executable, "-I", "-B", str(ROOT / "scripts/deploy_local/py/test_runner.py"),
                 "--post-deploy", "--json", "--config", str(config)],
                capture_output=True, text=True,
                env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1", HOME=tmp, TMPDIR=tmp),
            )
            combined = ran.stdout + ran.stderr
            self.assertNotIn("No module named 'deploy_local'", combined)
            self.assertNotIn("No module named \"deploy_local\"", combined)
            payload = json.loads(ran.stdout)
            self.assertEqual(payload["status"], "fail")
            details = " ".join(row.get("detail") or "" for row in payload["summary"]["cases"])
            self.assertNotIn("deploy_local", details)

    def test_dl30_loopback_tls_uses_real_connector(self):
        with tempfile.TemporaryDirectory() as tmp:
            ca_key = Path(tmp) / "ca.key"
            ca_crt = Path(tmp) / "ca.crt"
            leaf_key = Path(tmp) / "leaf.key"
            leaf_csr = Path(tmp) / "leaf.csr"
            leaf_crt = Path(tmp) / "leaf.crt"
            ext = Path(tmp) / "leaf.ext"
            _openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(ca_key),
                     "-out", str(ca_crt), "-days", "2", "-subj", "/CN=DL30 CA",
                     "-addext", "basicConstraints=critical,CA:TRUE",
                     "-addext", "keyUsage=critical,keyCertSign,cRLSign",
                     "-addext", "subjectKeyIdentifier=hash")
            _openssl("req", "-new", "-newkey", "rsa:2048", "-nodes", "-keyout", str(leaf_key),
                     "-out", str(leaf_csr), "-subj", "/CN=gw.example.test")
            ext.write_text(
                "basicConstraints=critical,CA:FALSE\n"
                "keyUsage=critical,digitalSignature,keyEncipherment\n"
                "extendedKeyUsage=serverAuth\n"
                "subjectAltName=DNS:gw.example.test\n"
                "subjectKeyIdentifier=hash\n"
                "authorityKeyIdentifier=keyid,issuer\n",
                encoding="utf-8",
            )
            _openssl("x509", "-req", "-in", str(leaf_csr), "-CA", str(ca_crt), "-CAkey", str(ca_key),
                     "-CAcreateserial", "-out", str(leaf_crt), "-days", "2", "-extfile", str(ext))
            text = _openssl("x509", "-in", str(leaf_crt), "-noout", "-text")
            self.assertIn("Authority Key Identifier", text)
            seen = []

            class Handler:
                def __init__(self, conn):
                    self.conn = conn

                def serve(self):
                    try:
                        data = self.conn.recv(4096)
                        seen.append(data)
                        if data.startswith(b"GET /api/health"):
                            body = b"ok"
                            self.conn.sendall(
                                b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n" + body
                            )
                        else:
                            self.conn.sendall(
                                b"HTTP/1.1 302 Found\r\nLocation: /zh/\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                            )
                    finally:
                        self.conn.close()

            server = socket.socket()
            server.bind(("127.0.0.1", 0))
            server.listen(5)
            port = server.getsockname()[1]
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(str(leaf_crt), str(leaf_key))

            def accept_loop():
                server.settimeout(3)
                try:
                    while True:
                        conn, _addr = server.accept()
                        try:
                            tls_conn = context.wrap_socket(conn, server_side=True)
                        except ssl.SSLError:
                            conn.close()
                            continue
                        Handler(tls_conn).serve()
                except OSError:
                    return

            thread = threading.Thread(target=accept_loop, daemon=True)
            thread.start()
            try:
                ok = tls.default_connector("127.0.0.1", port, {
                    "path": "/api/health", "host_header": "gw.example.test:" + str(port),
                    "server_hostname": "gw.example.test", "ca_file": str(ca_crt), "tls": True,
                })
                self.assertTrue(ok["verified"], ok)
                self.assertEqual(ok["status"], 200)
                root = tls.default_connector("127.0.0.1", port, {
                    "path": "/", "host_header": "gw.example.test:" + str(port),
                    "server_hostname": "gw.example.test", "ca_file": str(ca_crt), "tls": True,
                })
                self.assertTrue(root["verified"], root)
                self.assertEqual(root["status"], 302)
                refused = tls.default_connector("127.0.0.1", port, {
                    "path": "/api/health", "host_header": "gw.example.test",
                    "server_hostname": "gw.example.test", "ca_file": None, "tls": True,
                })
                self.assertEqual(refused["error"], "certificate-verify-failed")
                san = tls.default_connector("127.0.0.1", port, {
                    "path": "/api/health", "host_header": "unlisted.invalid",
                    "server_hostname": "unlisted.invalid", "ca_file": str(ca_crt), "tls": True,
                })
                self.assertEqual(san["error"], "hostname-mismatch")
                before = len(seen)
                plain = tls.default_connector("127.0.0.1", port, {
                    "path": "/api/health", "host_header": "gw.example.test", "tls": False,
                })
                self.assertNotEqual(plain.get("status"), 200)
                self.assertEqual(len(seen), before)
            finally:
                server.close()
                thread.join(timeout=2)

    def test_dl30_cli_and_installer_are_wired(self):
        source = (ROOT / "scripts/deploy_local/sh_40_ops.sh").read_text(encoding="utf-8")
        self.assertIn("dl_external_probe()", source)
        installer = (ROOT / "deploy-local.sh").read_text(encoding="utf-8")
        self.assertIn("dl_external_probe()", installer)
        stderr = io.StringIO()
        rc = app.cli_main(["test", "--external-probe"], stdout=io.StringIO(), stderr=stderr, environ={})
        self.assertEqual(rc, 2)
        self.assertEqual(json.loads(stderr.getvalue())["error"]["code"], "UNKNOWN_ARGUMENT")
        bad = subprocess.run(
            ["bash", "-c", 'source "$1"; dl_external_probe 127.0.0.1 not-a-port', "_",
             str(ROOT / "scripts/deploy_local/sh_40_ops.sh")],
            capture_output=True, text=True,
        )
        self.assertEqual(bad.returncode, 2, bad.stderr + bad.stdout)
        self.assertIn("EXTERNAL_PORT_INVALID", bad.stdout)
        mode = subprocess.run(
            ["bash", "-c",
             'source "$1"; dl_external_probe 127.0.0.1 1 --mode storage-only --object-port 1 --web-port 1',
             "_", str(ROOT / "scripts/deploy_local/sh_40_ops.sh")],
            capture_output=True, text=True,
        )
        combined = mode.stdout + mode.stderr
        self.assertNotIn("unknown probe flag --mode", combined)
        self.assertNotIn("EXTERNAL_ARGUMENT_INVALID", combined)

    def test_dl30_dispatch_exits_zero_on_healthy_probe(self):
        gateway = Gateway()
        original = tls.default_connector
        tls.default_connector = gateway
        try:
            with tempfile.TemporaryDirectory() as tmp:
                conf = _write_conf(tmp)
                rc = tls.dispatch([
                    "--external-probe", "gw.example.test", "8443", "/tmp/ca.crt",
                    "--sni", "gw.example.test", "--host-header", "gw.example.test",
                    "--web-port", "8443", "--object-port", "10443",
                    "--gateway-config", conf,
                ])
                self.assertEqual(rc, 0)
                storage = tls.dispatch([
                    "--external-probe", "gw.example.test", "10443", "/tmp/ca.crt",
                    "--mode", "storage-only", "--sni", "gw.example.test",
                    "--host-header", "gw.example.test", "--object-port", "10443",
                    "--gateway-config", conf,
                ])
                self.assertEqual(storage, 0)
                ports = {call["port"] for call in gateway.calls}
                self.assertIn(8443, ports)
                self.assertIn(10443, ports)
        finally:
            tls.default_connector = original

    def test_dl30_resolve_gateway_discovers_default_conf_from_state_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            deploy_dir = Path(tmp) / "deploy"
            stale_dir = deploy_dir / "secrets" / "mega2"
            stale_dir.mkdir(parents=True)
            stale_conf = stale_dir / "stale.conf"
            stale_conf.write_text(WRONG_OBJECT_CONF, encoding="utf-8")
            (stale_dir / "gateway.json").write_text(
                json.dumps({
                    "services": {
                        "nginx": {
                            "volumes": [{
                                "type": "bind",
                                "source": str(stale_conf),
                                "target": "/etc/nginx/conf.d/default.conf",
                            }],
                        },
                    },
                }),
                encoding="utf-8",
            )

            state_dir = deploy_dir / "secrets" / "krd53-test"
            rel_dir = state_dir / "gateway-rel1"
            rel_dir.mkdir(parents=True)
            active_conf = rel_dir / "default.conf"
            active_conf.write_text(OBJECT_CONF, encoding="utf-8")
            (state_dir / "gateway.json").write_text(
                json.dumps({
                    "services": {
                        "nginx": {
                            "labels": {"ai.gitmega.deploy-local.gateway": "1"},
                            "volumes": [{
                                "type": "bind",
                                "source": str(active_conf),
                                "target": "/etc/nginx/conf.d/default.conf",
                                "read_only": True,
                            }],
                        },
                    },
                }),
                encoding="utf-8",
            )

            env = {
                "MEGA2_DEPLOY_DIR": str(deploy_dir),
                "HOME": tmp,
            }
            with mock.patch.dict(os.environ, env, clear=False):
                os.environ.pop("AUTHORITY_ROOT", None)
                plan = make_plan()
                plan["state_dir"] = str(state_dir)
                plan["project"] = "krd53-test"
                resolved = ro.resolve_gateway(plan)
                self.assertEqual(resolved["gateway_config"], str(active_conf))
                ro._case_external_objects(plan, Gateway(live_shaped=True))

                empty_state = deploy_dir / "secrets" / "missing-proj"
                empty_state.mkdir(parents=True)
                missing_plan = make_plan()
                missing_plan["state_dir"] = str(empty_state)
                missing_plan["project"] = "missing-proj"
                with mock.patch.dict(os.environ, {"MEGA2_DEPLOY_DIR": str(deploy_dir / "other")}, clear=False):
                    resolved_missing = ro.resolve_gateway(missing_plan)
                    self.assertIsNone(resolved_missing["gateway_config"])
                    with self.assertRaises(AssertionError) as raised:
                        ro._case_external_objects(missing_plan, Gateway(live_shaped=True))
                    self.assertIn("HOST_EVIDENCE_MISSING", str(raised.exception))

    def test_dl30_methods_contain_assertions(self):
        tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
        empty = []
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, ast.FunctionDef) and item.name.startswith("test_"):
                        if not any(
                            isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)
                            and child.func.attr.startswith("assert")
                            for child in ast.walk(item)
                        ):
                            empty.append(item.name)
        self.assertEqual(empty, [])


if __name__ == "__main__":
    unittest.main()
