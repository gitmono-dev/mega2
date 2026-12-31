import http.server
import json
import os
from pathlib import Path
import runpy
import socketserver
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import platform_probe as p

ROOT = Path(__file__).resolve().parents[2]


class _UnixHTTPServer(socketserver.UnixStreamServer):
    allow_reuse_address = True


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.host = "unix:///var/run/docker.sock"
        self.info = dict(ID="local", ServerAPIVersion="1.47", SecurityOptions=["name=seccomp"], OSType="linux")
        self.status = "Running"
        self.context_name = "default"

    def run_cmd(self, args, **kwargs):
        self.calls.append(args)
        if args[:2] == ["docker", "context"] or (len(args) >= 3 and args[1] == "context"):
            return json.dumps([{"Name": self.context_name, "Endpoints": {"docker": {"Host": self.host}}}])
        if "inspect" in args and "image" in args:
            return json.dumps([{"Id": "sha256:busybox"}])
        if "info" in args:
            return json.dumps(self.info)
        if "status" in args:
            return self.status
        if "version" in args:
            return "1.48"
        return "id"

    def engine(self, system="Linux", dry=False, **env):
        return p.Engine(self.run_cmd, system, env, dry=dry)

    def refuse(self, code, fn, *args, **kwargs):
        with self.assertRaises(p.Refusal) as raised:
            fn(*args, **kwargs)
        self.assertEqual(raised.exception.code, code)
        self.assertTrue(str(raised.exception))
        return raised.exception

    def test_dl09_pin_and_drift(self):
        e = self.engine()
        snap = e.snapshot()
        self.assertEqual((snap.ServerAPIVersion, snap.mode), ("1.47", "rootful"))
        self.assertEqual(e.check(snap), ["docker", "--host", snap.endpoint])
        self.info["ID"] = "other"
        err = self.refuse("ENGINE_DRIFT", e.mutate, snap, ["start", "test"])
        self.assertIn("drift", str(err))
        self.assertFalse(any("start" in a for a in self.calls))
        dry_engine = self.engine(dry=True)
        self.refuse("ENGINE_DRIFT", dry_engine.check, snap)

    def test_dl09_wizard_resource_requests_keep_original_daemon(self):
        self.info.update(ID="daemon-A", OperatingSystem="OrbStack")
        engine = self.engine("Darwin")
        original = p.asdict(engine.snapshot())
        with tempfile.TemporaryDirectory() as tmp:
            final = Path(tmp) / "final.json"
            final.write_text(json.dumps({"services": {"web": {"image": "example/web:latest"}}}))
            script = """
set -eu
source ./deploy-local.sh
ENGINE_SNAPSHOT=$1
TMP_DIR=$2
_dl_storage_list() { echo "$TMP_DIR"; }
_dl_write_resource_request "$TMP_DIR/resources-budget.json" 0 "" always
_dl_write_resource_request "$TMP_DIR/resources-req.json" 1 "$TMP_DIR/final.json" always
"""
            run = subprocess.run(["bash", "-c", script, "wizard", json.dumps(original), tmp],
                                 cwd=ROOT, capture_output=True, text=True, timeout=30)
            self.assertEqual(run.returncode, 0, run.stderr)
            for suffix, online in (("budget", False), ("req", True)):
                request = json.loads((Path(tmp) / f"resources-{suffix}.json").read_text())
                self.assertEqual(request["engine"], original)
                self.assertIs(request["online"], online)
                self.info["ID"] = "daemon-B"
                self.calls.clear()
                with mock.patch.object(p, "resolve_image") as resolve, mock.patch.object(p, "compose_caps") as caps:
                    self.refuse("ENGINE_DRIFT", p.resources, engine, request)
                    caps.assert_not_called()
                    resolve.assert_not_called()
                self.assertTrue(any("info" in args for args in self.calls))
                self.assertFalse(any("pull" in args or "run" in args for args in self.calls), self.calls)

    def test_dl09_remote_override_and_context(self):
        self.refuse("REMOTE_ENGINE", self.engine(DOCKER_HOST="tcp://example.org").snapshot)
        # DOCKER_HOST alone is used without inspecting the context.
        self.refuse(
            "REMOTE_ENGINE",
            self.engine(DOCKER_HOST="tcp://remote.example:2376").snapshot,
        )
        self.assertFalse(any("context" in a for a in self.calls))
        # Both selectors set and agreeing on one local socket is accepted.
        self.context_name = "orbstack"
        self.host = "unix:///var/run/custom.sock"
        snap = self.engine(DOCKER_HOST="unix:///var/run/custom.sock", DOCKER_CONTEXT="orbstack").snapshot()
        self.assertEqual(snap.endpoint, "unix:///var/run/custom.sock")
        self.assertTrue(any("context" in a for a in self.calls))
        # DOCKER_CONTEXT alone verifies Name match and rejects mismatch.
        self.calls.clear()
        self.assertEqual(
            self.engine(DOCKER_CONTEXT="orbstack").snapshot().endpoint,
            "unix:///var/run/custom.sock",
        )
        self.refuse("PLATFORM_PREFLIGHT", self.engine(DOCKER_CONTEXT="wrong").snapshot)
        # A context that resolves to a remote endpoint is refused.
        self.host = "ssh://remote"
        self.refuse("REMOTE_ENGINE", self.engine().snapshot)
        self.assertFalse(any(a[-3:] == ["info", "--format", "json"] for a in self.calls if "ssh://remote" in a))

    def test_dl09_selector_conflict_both_directions(self):
        # DOCKER_HOST local, DOCKER_CONTEXT resolving elsewhere.
        self.context_name = "orbstack"
        self.host = "unix:///Users/x/.orbstack/run/docker.sock"
        err = self.refuse(
            "ENGINE_SELECTOR_CONFLICT",
            self.engine(DOCKER_HOST="unix:///var/run/custom.sock", DOCKER_CONTEXT="orbstack").snapshot,
        )
        self.assertIn("DOCKER_HOST", str(err))
        self.assertIn("DOCKER_CONTEXT", str(err))
        self.assertFalse(any("info" in a for a in self.calls))
        # The other direction: DOCKER_HOST remote, DOCKER_CONTEXT resolving locally.
        self.calls.clear()
        self.host = "unix:///var/run/docker.sock"
        err = self.refuse(
            "ENGINE_SELECTOR_CONFLICT",
            self.engine(DOCKER_HOST="tcp://remote.example:2376", DOCKER_CONTEXT="orbstack").snapshot,
        )
        self.assertIn("tcp://remote.example:2376", str(err))
        self.assertFalse(any("info" in a for a in self.calls))

    def test_dl09_api_fallback(self):
        del self.info["ServerAPIVersion"]
        self.assertEqual(self.engine().snapshot().ServerAPIVersion, "1.48")

    def test_dl09_api_fallback_drift_and_invalid(self):
        del self.info["ServerAPIVersion"]
        info_calls = 0

        def drifting_run(args, **kwargs):
            nonlocal info_calls
            self.calls.append(args)
            if "context" in args:
                return json.dumps([{"Name": "default", "Endpoints": {"docker": {"Host": self.host}}}])
            if "info" in args:
                info_calls += 1
                payload = dict(self.info)
                if info_calls >= 2:
                    payload["ID"] = "other"
                return json.dumps(payload)
            if "version" in args:
                return "1.48"
            return "id"

        self.refuse("ENGINE_DRIFT", p.Engine(drifting_run, "Linux", {}).snapshot)
        self.assertEqual(info_calls, 2)

        # Missing or malformed ServerAPIVersion must fail closed.
        for bad_ver in ("", "1", "abc", "1.47-beta"):
            self.info = dict(ID="local", SecurityOptions=["name=seccomp"], OSType="linux")
            def bad_ver_run(args, _v=bad_ver, **kwargs):
                if "version" in args:
                    return _v
                return self.run_cmd(args, **kwargs)
            self.refuse("PLATFORM_PREFLIGHT", p.Engine(bad_ver_run, "Linux", {}).snapshot)

    def test_dl09_dry_unix_info_version_and_validation(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            sock_path = Path(tmp) / "d.sock"

            class Handler(http.server.BaseHTTPRequestHandler):
                def do_GET(self_h):
                    body = json.dumps({"ID": "unix-daemon"}).encode("utf-8")
                    self_h.send_response(200)
                    self_h.send_header("API-Version", "1.46")
                    self_h.send_header("Content-Length", str(len(body)))
                    self_h.end_headers()
                    self_h.wfile.write(body)

                def log_message(self_h, format, *args):
                    return

            srv = _UnixHTTPServer(str(sock_path), Handler)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                self.host = f"unix://{sock_path}"
                del self.info["ServerAPIVersion"]
                self.info["ID"] = "unix-daemon"
                snap = self.engine(dry=True).snapshot()
                self.assertEqual(snap.ServerAPIVersion, "1.46")
                self.assertEqual(snap.DaemonID, "unix-daemon")
                # Drift on /info ID check raises ENGINE_DRIFT.
                self.refuse("ENGINE_DRIFT", p.info_version, self.host, "other-daemon", 2)
            finally:
                srv.shutdown()
                srv.server_close()

        # OSType != linux, missing DaemonID, Darwin without OrbStack, socket permission denied.
        self.host = "unix:///var/run/docker.sock"
        self.info = dict(ID="local", ServerAPIVersion="1.47", SecurityOptions=[], OSType="windows")
        self.refuse("PLATFORM_PREFLIGHT", self.engine("Linux").snapshot)
        self.info = dict(ID="local", ServerAPIVersion="1.47", SecurityOptions=[], OSType="linux", OperatingSystem="Docker Desktop")
        self.refuse("PLATFORM_PREFLIGHT", self.engine("Darwin").snapshot)
        self.info = dict(ID="  ", ServerAPIVersion="1.47", SecurityOptions=[], OSType="linux")
        self.refuse("PLATFORM_PREFLIGHT", self.engine("Linux").snapshot)

        # Socket permission denied must raise PLATFORM_PREFLIGHT, not VOLUME_DENIED.
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "fake_docker.py"
            fake.write_text("import sys\nsys.stderr.write('permission denied while trying to connect to the Docker daemon socket\\n')\nsys.exit(1)\n", encoding="utf-8")
            self.refuse("PLATFORM_PREFLIGHT", p.command, [sys.executable, str(fake)])

    def test_dl09_modes(self):
        for option, expected in [("userns", "userns-remap"), ("rootless", "rootless")]:
            self.info["SecurityOptions"] = ["name=" + option]
            self.assertEqual(self.engine().snapshot().mode, expected)
        for opts in [["name=userns-custom"], ["uidmap=4"], ["name=rootless", "name=userns"], None]:
            self.info["SecurityOptions"] = opts
            self.refuse("UNKNOWN_UID_MAP", self.engine().snapshot)

    def test_dl09_orb(self):
        self.info["OperatingSystem"] = "OrbStack"
        e = self.engine("Darwin")
        e.preflight()
        dns = [a for a in self.calls if "nslookup" in a]
        self.assertEqual(len(dns), 1)
        self.assertTrue(dns[0][-1].endswith(".orb.local"))
        self.assertEqual(dns[0][dns[0].index("exec"):dns[0].index("exec") + 2], ["exec", "id"])
        self.assertIn("rm", self.calls[-1])
        # A flaky first answer is retried inside the container, then succeeds.
        self.calls.clear()
        attempts = {"n": 0}

        def flaky(args, **kwargs):
            if "nslookup" in args:
                attempts["n"] += 1
                if attempts["n"] < 3:
                    raise p.Refusal("PLATFORM_PREFLIGHT", "nslookup: probe not found")
            return self.run_cmd(args, **kwargs)

        e.run = flaky
        with mock.patch.object(p.time, "sleep"):
            e.preflight()
        self.assertEqual(attempts["n"], 3)
        self.assertIn("rm", self.calls[-1])
        # All three attempts failing refuses and still removes the container.
        self.calls.clear()
        attempts["n"] = 0

        def failing(args, **kwargs):
            if "nslookup" in args:
                attempts["n"] += 1
                raise p.Refusal("PLATFORM_PREFLIGHT", "nslookup: probe not found")
            return self.run_cmd(args, **kwargs)

        e.run = failing
        with mock.patch.object(p.time, "sleep"):
            err_dns = self.refuse("PLATFORM_PREFLIGHT", e.preflight)
        self.assertEqual(attempts["n"], p.ORB_DNS_ATTEMPTS)
        self.assertIn("OrbStack DNS failed", str(err_dns))
        self.assertIn("rm", self.calls[-1])
        e.run = self.run_cmd
        self.status = "Not running"
        err = self.refuse("PLATFORM_PREFLIGHT", e.preflight)
        self.assertIn("OrbStack not running", str(err))

    def test_dl09_orb_missing_probe_image_pull_and_never(self):
        self.info["OperatingSystem"] = "OrbStack"
        present = False
        calls = []

        def image_run(args, **kwargs):
            nonlocal present
            calls.append((args, kwargs.get("timeout")))
            if "context" in args:
                return json.dumps([{"Name": "default", "Endpoints": {"docker": {"Host": self.host}}}])
            if "info" in args:
                return json.dumps(self.info)
            if "status" in args:
                return "Running"
            if "image" in args and "inspect" in args:
                if not present:
                    raise p.Refusal("PLATFORM_PREFLIGHT", "No such image: busybox:1.36")
                return "[]"
            if "pull" in args:
                present = True
                return "Pulled"
            if "nslookup" in args:
                return "ok"
            return "cid123"

        # Pull policy 'never' refuses with actionable busybox:1.36 hint without pulling.
        err = self.refuse(
            "PLATFORM_PREFLIGHT",
            p.Engine(image_run, "Darwin", {"MEGA2_DEPLOY_PULL_POLICY": "never"}).preflight,
        )
        self.assertIn("busybox:1.36", str(err))
        self.assertFalse(any("pull" in a for a, _ in calls))

        # Default policy is 'missing': a cached image is used without pulling.
        calls.clear()
        present = True
        p.Engine(image_run, "Darwin", {}).preflight()
        self.assertFalse(any("pull" in a for a, _ in calls))
        self.assertTrue(any("run" in a and "--pull=never" in a for a, _ in calls))

        # Default policy pulls busybox:1.36 once when it is absent, with the long pull timeout.
        calls.clear()
        present = False
        p.Engine(image_run, "Darwin", {}).preflight()
        pulls = [(a, timeout) for a, timeout in calls if "pull" in a and "busybox:1.36" in a]
        self.assertEqual(len(pulls), 1)
        self.assertEqual(pulls[0][1], p.PULL_TIMEOUT)
        self.assertGreaterEqual(p.PULL_TIMEOUT, 30)
        self.assertLessEqual(p.PULL_TIMEOUT, 60)

        # always still pulls even when the helper image is already cached.
        calls.clear()
        present = True
        p.Engine(image_run, "Darwin", {"MEGA2_DEPLOY_PULL_POLICY": "always"}).preflight()
        self.assertTrue(any("pull" in a and "busybox:1.36" in a for a, _ in calls))

        # A cached image with no network must still pass under the default policy.
        calls.clear()
        present = True

        def offline_run(args, **kwargs):
            if "pull" in args:
                raise p.Refusal("PLATFORM_PREFLIGHT", "network unreachable")
            return image_run(args, **kwargs)

        p.Engine(offline_run, "Darwin", {}).preflight()
        self.assertFalse(any("pull" in a for a, _ in calls))

    def test_dl09_probe_image_propagates_uidmap_refusal(self):
        self.info["OperatingSystem"] = "OrbStack"
        info_calls = 0
        calls = []

        def uidmap_run(args, **kwargs):
            nonlocal info_calls
            calls.append(args)
            if "context" in args:
                return json.dumps([{"Name": "default", "Endpoints": {"docker": {"Host": self.host}}}])
            if "info" in args:
                info_calls += 1
                payload = dict(self.info)
                if info_calls >= 2:
                    payload["SecurityOptions"] = ["uidmap=4"]
                return json.dumps(payload)
            if "status" in args:
                return "Running"
            if "image" in args and "inspect" in args:
                raise p.Refusal("PLATFORM_PREFLIGHT", "No such image: busybox:1.36")
            if "pull" in args:
                return "Pulled"
            return "cid123"

        err = self.refuse(
            "UNKNOWN_UID_MAP",
            p.Engine(uidmap_run, "Darwin", {}).preflight,
        )
        self.assertIn("UID", str(err).upper())
        self.assertFalse(any("pull" in a for a in calls))
        self.assertFalse(any("run" in a for a in calls))

    def _wizard_engine_fakes(self, bin_dir, log_file, daemon_file, sock_file=None, os_file=None):
        sock_line = ""
        sock_use = '"unix:///var/run/docker.sock"'
        if sock_file is not None:
            sock_line = f"sock = pathlib.Path({str(sock_file)!r}).read_text().strip()"
            sock_use = "sock"
        os_line = 'os_name = "linux"'
        if os_file is not None:
            os_line = f"os_name = pathlib.Path({str(os_file)!r}).read_text().strip()"
        (bin_dir / "docker").write_text(
            f"""#!/usr/bin/env python3
import json, pathlib, sys
args = sys.argv[1:]
pathlib.Path({str(log_file)!r}).open("a").write(" ".join(args) + "\\n")
daemon = pathlib.Path({str(daemon_file)!r}).read_text().strip()
{sock_line}
{os_line}
if args[:2] == ["context", "inspect"]:
    print(json.dumps([{{"Name": "default", "Endpoints": {{"docker": {{"Host": {sock_use}}}}}}}]))
elif "compose" in args and "version" in args:
    print("2.24.4")
elif "compose" in args and "config" in args:
    print(json.dumps({{"services": {{"probe": {{"pull_policy": "never"}}}}}}))
elif "compose" in args and "--help" in args:
    print("--pull string always missing never --policy --no-deps --no-start")
elif "info" in args:
    print(json.dumps({{"ID": daemon, "ServerAPIVersion": "1.47", "SecurityOptions": ["name=seccomp"], "OSType": "linux", "OperatingSystem": "OrbStack" if os_name == "Darwin" else "Ubuntu", "MemTotal": 10**11}}))
elif "version" in args:
    print("27.0.0")
elif "image" in args and "inspect" in args:
    print("[]")
elif "nslookup" in args:
    print("ok")
else:
    print("ok")
""",
            encoding="utf-8",
        )
        (bin_dir / "docker").chmod(0o755)
        (bin_dir / "orbctl").write_text("#!/bin/sh\necho Running\n", encoding="utf-8")
        (bin_dir / "orbctl").chmod(0o755)
        (bin_dir / "orb").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (bin_dir / "orb").chmod(0o755)
        (bin_dir / "lsof").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (bin_dir / "lsof").chmod(0o755)

    def _wizard_harness(self, tmp_work, state_dir, gw_dir, uname):
        return f"""
set -euo pipefail
source "{ROOT / 'deploy-local.sh'}"
TMP_DIR="{tmp_work}"
TUI_LOG="{tmp_work}/tui.log"
: > "$TUI_LOG"
STATE_DIR="{state_dir}"
GATEWAY_DIR="{gw_dir}"
OVERRIDE_FILE="{gw_dir}/deploy-local.compose.yml"
COMPOSE_FILE="{ROOT / 'linux-storage-only-compose.yml'}"
COMPOSE_DIR="{ROOT}"
PROJECT="proj"
PLATFORM="linux"
MODE="storage"
ACCESS="local"
VOLUME_ACTION="wipe"
VOL_DIR_POSTGRES=""
VOL_DIR_RUSTFS=""
VOL_DIR_REDIS=""
VOL_DIR_MEGA2=""
ARTIFACTS_ENABLED=false
curl() {{ cat "$TMP_DIR/health.json"; }}
OCI_ENABLED=false
RECREATE=0
DEPLOY_PULL_POLICY=never
PORT_MEGA2=8080
PORT_WEB=3000
PORT_COLLAB=3001
ADMIN_LIST=""
ADMIN_EMAILS=""
SAVED_ADMIN_LIST=""
SAVED_ADMIN_EMAILS=""
FEISHU_ENABLED=0
TEST_ACCOUNT_ENABLED=false
IMAGE_MEGA2=genedna/mega2:latest
IMAGE_WEB=genedna/megaui:latest
IMAGE_DBINIT=genedna/megaui-db-init:latest
IMAGE_COLLAB=genedna/megaui-collab:latest
IMAGE_NGINX=nginx:latest
GATEWAY_IMAGE=nginx:latest
SSH_ENABLED=false
BIND_IP=""
DOMAIN=""
uname() {{ echo {uname}; }}
tui_keep_log() {{ :; }}
tui_stepper() {{ :; }}
tui_task_start() {{ :; }}
tui_task_end() {{ :; }}
tui_run() {{ "$@"; }}
die() {{ echo "DIED:$1" >&2; exit 2; }}
make_py_runtime
export MEGA2_DEPLOY_HOST_OS="{uname}"
check_host
"""

    def test_dl09_wizard_check_host_runs_on_both_platforms(self):
        for uname in ("Linux", "Darwin"):
            with self.subTest(uname=uname), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                bin_dir = root / "bin"
                bin_dir.mkdir()
                state_dir = root / "state"
                state_dir.mkdir()
                gw_dir = state_dir / "secrets" / "proj"
                gw_dir.mkdir(parents=True, mode=0o700)
                tmp_work = root / "tmpwork"
                tmp_work.mkdir(mode=0o700)
                log_file = root / "docker.calls"
                daemon_file = root / "daemon.id"
                daemon_file.write_text("daemon-A", encoding="utf-8")
                os_file = root / "os.name"
                os_file.write_text(uname, encoding="utf-8")
                self._wizard_engine_fakes(bin_dir, log_file, daemon_file, os_file=os_file)
                script = self._wizard_harness(tmp_work, state_dir, gw_dir, uname) + 'printf "%s\\n" "$ENGINE_ENDPOINT"\n'
                env = dict(
                    os.environ,
                    PATH=str(bin_dir) + os.pathsep + os.environ["PATH"],
                    TMPDIR=str(tmp_work),
                    MEGA2_DEPLOY_LANG="en",
                    MEGA2_DEPLOY_PULL_POLICY="never",
                )
                proc = subprocess.run(["bash", "-c", script], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(proc.stdout.strip(), "unix:///var/run/docker.sock")
                recorded = [line.split() for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
                self.assertTrue(recorded, "check_host made no engine calls")
                for args in recorded:
                    if args[:1] == ["compose"] or args[:2] == ["context", "inspect"]:
                        continue
                    self.assertIn("--host", args, args)
                    self.assertEqual(args[args.index("--host") + 1], "unix:///var/run/docker.sock")
                if uname == "Darwin":
                    self.assertTrue((bin_dir / "orbctl").exists())
                    self.assertTrue(any("run" in a and "--pull=never" in a for a in recorded))

    def test_dl09_wizard_pin_and_drift_regression(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            state_dir = root / "state"
            state_dir.mkdir()
            gw_dir = state_dir / "secrets" / "proj"
            gw_dir.mkdir(parents=True, mode=0o700)
            tmp_work = root / "tmpwork"
            tmp_work.mkdir(mode=0o700)
            log_file = root / "docker.calls"
            daemon_file = root / "daemon.id"
            daemon_file.write_text("daemon-A", encoding="utf-8")
            os_file = root / "os.name"
            os_file.write_text("Linux", encoding="utf-8")
            self._wizard_engine_fakes(bin_dir, log_file, daemon_file, os_file=os_file)

            sh_test_env_line = f'DAEMON_FILE="{daemon_file}"\n'
            sh_test = self._wizard_harness(tmp_work, state_dir, gw_dir, "Linux") + sh_test_env_line + 'echo daemon-B > "$DAEMON_FILE"\napply_stack\n'
            env = dict(
                os.environ,
                PATH=str(bin_dir) + os.pathsep + os.environ["PATH"],
                TMPDIR=str(tmp_work),
                MEGA2_DEPLOY_LANG="en",
                MEGA2_DEPLOY_PULL_POLICY="never",
            )
            proc = subprocess.run(["bash", "-c", sh_test], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertIn("ENGINE_DRIFT", proc.stderr)
            recorded = "\n".join(
                line for line in log_file.read_text(encoding="utf-8").split("compose version --short\n", 1)[1].splitlines()
                if "--help" not in line and "--dry-run" not in line
            )
            self.assertNotIn("down -v", recorded)
            self.assertNotIn(" up ", recorded)
            self.assertNotIn("rm -f", recorded)

            # Also verify context switch A -> B between snapshot and apply_stack fails closed.
            daemon_file.write_text("daemon-A", encoding="utf-8")
            log_file.write_text("", encoding="utf-8")
            sock_file = root / "sock.uri"
            sock_file.write_text("unix:///var/run/docker-a.sock", encoding="utf-8")
            self._wizard_engine_fakes(bin_dir, log_file, daemon_file, sock_file, os_file=os_file)
            sh_ctx = (self._wizard_harness(tmp_work, state_dir, gw_dir, "Linux")
                      + f'SOCK_FILE="{sock_file}"\n'
                      + 'echo unix:///var/run/docker-b.sock > "$SOCK_FILE"\napply_stack\n')
            proc_ctx = subprocess.run(["bash", "-c", sh_ctx], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
            self.assertEqual(proc_ctx.returncode, 2, proc_ctx.stdout + proc_ctx.stderr)
            self.assertIn("ENGINE_DRIFT", proc_ctx.stderr)
            recorded_ctx = "\n".join(
                line for line in log_file.read_text(encoding="utf-8").split("compose version --short\n", 1)[1].splitlines()
                if "--help" not in line and "--dry-run" not in line
            )
            self.assertNotIn("down -v", recorded_ctx)
            self.assertNotIn(" up ", recorded_ctx)
            self.assertNotIn("rm -f", recorded_ctx)

            # Verify check_host checks python3 before running dl_engine_snapshot.
            sh_nopy = f"""
set -euo pipefail
source "{ROOT / 'deploy-local.sh'}"
TMP_DIR="{tmp_work}"
TUI_LOG="{tmp_work}/tui.log"
tui_task_start() {{ :; }}
die() {{ echo "DIED:$1" >&2; exit 2; }}
command() {{
  if [[ "$1" == "-v" && "$2" == "python3" ]]; then return 1; fi
  builtin command "$@"
}}
check_host
"""
            proc_nopy = subprocess.run(["bash", "-c", sh_nopy], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
            self.assertEqual(proc_nopy.returncode, 2, proc_nopy.stdout + proc_nopy.stderr)
            self.assertIn("Python 3 is required", proc_nopy.stderr)

    def test_dl09_wizard_drift_before_each_mutation(self):
        """Every mutating boundary re-verifies the pin immediately before it acts."""
        wizard = (ROOT / "scripts" / "deploy_local" / "sh_10_wizard.sh").read_text(encoding="utf-8")
        apply = wizard[wizard.index("apply_stack() {"):wizard.index("\nremove_our_gateway() {")]
        removal = wizard[wizard.index("remove_our_gateway() {"):wizard.index("\nstart_gateway() {")]
        ordered = (
            ("before the gateway removal loop", "dl28_run_stderr_to_log remove_our_gateway"),
            ("before the volume wipe", "docker_compose down -v"),
            ("before host file publication", "mkdir -p \"$GATEWAY_DIR\""),
            ("before each legacy container removal", "dl_docker rm -f \"$legacy_id\""),
            ("before compose up", "docker_compose \"${up_args[@]}\""),
            ("before the cedar restart", "_dl_restart_mega2_with_cedar"),
        )
        cursor = 0
        for label, marker in ordered:
            at = apply.find(marker, cursor)
            self.assertGreater(at, cursor, label)
            window = apply[cursor:at]
            self.assertIn("dl_assert_engine_pin", window, label)
            cursor = at
        cedar = wizard[wizard.index("_dl_restart_mega2_with_cedar() {"):wizard.index("\n_dl_activate_pull_never() {")]
        self.assertLess(cedar.index("dl_assert_engine_pin"), cedar.index("docker_compose \"${cedar_up[@]}\""))
        # The removal loop re-verifies inside the loop, before every iteration.
        legacy = apply[apply.index("for legacy_id in $legacy_ids; do"):]
        self.assertLess(legacy.index("dl_assert_engine_pin"), legacy.index("dl_docker rm -f"))
        loop = removal[removal.index("for id in $ids"):]
        self.assertLess(loop.index("dl_assert_engine_pin"), loop.index("dl_docker rm -f"))

    def test_dl09_wizard_mid_apply_drift_aborts_before_rm_wipe_and_up(self):
        """Runtime drift mid-apply_stack aborts before rm -f, down -v, and up -d."""
        for phase in ("gateway_rm", "gateway_rm_keep", "wipe", "up"):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                bin_dir = root / "bin"
                bin_dir.mkdir()
                state_dir = root / "state"
                state_dir.mkdir()
                gw_dir = state_dir / "secrets" / "proj"
                gw_dir.mkdir(parents=True, mode=0o700)
                tmp_work = root / "tmpwork"
                tmp_work.mkdir(mode=0o700)
                log_file = root / "docker.calls"
                daemon_file = root / "daemon.id"
                daemon_file.write_text("daemon-A", encoding="utf-8")
                (bin_dir / "docker").write_text(
                    f"""#!/usr/bin/env python3
import json, pathlib, sys
args = sys.argv[1:]
pathlib.Path({str(log_file)!r}).open("a", encoding="utf-8").write(" ".join(args) + "\\n")
daemon_path = pathlib.Path({str(daemon_file)!r})
daemon = daemon_path.read_text(encoding="utf-8").strip()
phase = {phase!r}
if args[:2] == ["context", "inspect"]:
    print(json.dumps([{{"Name": "default", "Endpoints": {{"docker": {{"Host": "unix:///var/run/docker.sock"}}}}}}]))
elif "info" in args:
    print(json.dumps({{"ID": daemon, "ServerAPIVersion": "1.47", "SecurityOptions": ["name=seccomp"], "OSType": "linux", "OperatingSystem": "Ubuntu", "MemTotal": 10**11}}))
elif "version" in args:
    print("27.0.0")
elif "compose" in args and "version" in args:
    print("2.24.4")
elif "compose" in args and "config" in args and "--format" in args:
    if "--no-env-resolution" in args or "-" in args:
        print(json.dumps({{"services": {{"probe": {{"pull_policy": "never"}}}}}}))
    else:
        print(json.dumps({{"services": {{"mega2": {{"image": "genedna/mega2:latest", "environment": {{}}}}}}}}))
elif "compose" in args and "--help" in args:
    print("--pull string always missing never --policy --no-deps --no-start")
elif "ps" in args:
    joined = " ".join(args)
    if "ai.gitmega.deploy-local.gateway=1" in joined:
        if phase in ("gateway_rm", "gateway_rm_keep"):
            daemon_path.write_text("daemon-B", encoding="utf-8")
            print("gw-ctr-1")
        elif phase == "wipe":
            daemon_path.write_text("daemon-B", encoding="utf-8")
    elif "service=website-next" in joined and phase == "up":
        daemon_path.write_text("daemon-B", encoding="utf-8")
else:
    print("ok")
""",
                    encoding="utf-8",
                )
                (bin_dir / "docker").chmod(0o755)
                (bin_dir / "lsof").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                (bin_dir / "lsof").chmod(0o755)
                vol_action = "wipe" if phase in ("wipe", "gateway_rm") else "keep"
                sh_script = (
                    self._wizard_harness(tmp_work, state_dir, gw_dir, "Linux")
                    + f"""
VOLUME_ACTION="{vol_action}"
PORT_POSTGRES=15433
PORT_MEGA2=9000
PORT_REDIS=16380
PORT_RUSTFS=29000
run_python_code 'import json, sys; json.dump({{"services": {{"mega2": {{}}}}}}, open(sys.argv[1], "w"))' "$TMP_DIR/config.json"
run_builder() {{ echo "changed"; }}
cat >"$TMP_DIR/override.yml" <<'YAML'
services:
  mega2:
    environment: {{}}
YAML
dl29_resolve_tls() {{ return 0; }}
dl06_validate_scope_evidence() {{ return 0; }}
reset_builder_env() {{ :; }}
dl08_cedar_install_guard() {{ :; }}
dl06_stamp_scope_labels() {{ :; }}
dl06_verify_final_labels() {{ return 0; }}
dl_audit_bindings() {{ return 0; }}
dl06_orb_dns_probe() {{ return 0; }}
dl06_write_scope_evidence() {{ :; }}
dlwb_prepare_override() {{ DLWB_OVERRIDE_FILE="$TMP_DIR/dlwb-override.yml"; printf 'services: {{}}\n' > "$DLWB_OVERRIDE_FILE"; }}
dl07_backup_publication() {{ :; }}
dl07_restore_publication() {{ :; }}
dl07_verify_compose_stage() {{ return 0; }}
prepare_host_volume_dirs() {{ :; }}
dl_resources() {{
  cat >/dev/null
  printf '%s\\n' '{{"warnings":[],"compose":{{"up":{{"pull":true}},"run":{{"pull":true}}}},"digests":{{}}}}'
}}
dl_volumes() {{
  cat >/dev/null
  printf '%s\\n' '[]'
}}
dl_credentials() {{
  local dest=""
  if [[ "${{1:-}}" == wizard || "${{1:-}}" == stage || "${{1:-}}" == stage-candidate || "${{1:-}}" == commit-staged ]]; then
    dest="${{9:-}}"
  fi
  [[ -n "$dest" ]] || return 0
  cp "$TMP_DIR/final.json" "$dest"
  chmod 600 "$dest"
}}
apply_stack
"""
                )
                env = dict(
                    os.environ,
                    PATH=str(bin_dir) + os.pathsep + os.environ["PATH"],
                    TMPDIR=str(tmp_work),
                    MEGA2_DEPLOY_LANG="en",
                    MEGA2_DEPLOY_PULL_POLICY="never",
                )
                proc = subprocess.run(["bash", "-c", sh_script], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertIn("ENGINE_DRIFT", proc.stderr)
                recorded = "\n".join(
                    line for line in log_file.read_text(encoding="utf-8").splitlines()
                    if "--help" not in line and "--dry-run" not in line
                )
                self.assertNotIn("rm -f", recorded)
                self.assertNotIn("down -v", recorded)
                self.assertNotIn(" up ", recorded)
                if phase == "gateway_rm":
                    self.assertIn("ai.gitmega.deploy-local.gateway=1", recorded)
                    self.assertFalse((gw_dir / "deploy-local.compose.yml").exists())
                elif phase == "gateway_rm_keep":
                    self.assertIn("ai.gitmega.deploy-local.gateway=1", recorded)
                    self.assertTrue((gw_dir / "deploy-local.compose.yml").exists())
                elif phase == "wipe":
                    self.assertIn("ai.gitmega.deploy-local.gateway=1", recorded)
                    self.assertFalse((gw_dir / "deploy-local.compose.yml").exists())
                elif phase == "up":
                    self.assertIn("service=website-next", recorded)
                    self.assertTrue((gw_dir / "deploy-local.compose.yml").exists())

    def test_dl09_cli_wiring(self):
        bootstrap = ROOT / "scripts" / "deploy_local" / "py" / "_bootstrap.py"
        installer = ROOT / "deploy-local.sh"
        for cmd in (
            [sys.executable, "-I", "-B", str(bootstrap), "platform"],
            [str(installer), "platform"],
        ):
            proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, cwd=str(ROOT), timeout=15)
            self.assertEqual(proc.returncode, 2, proc.stderr)
            payload = json.loads(proc.stderr)
            self.assertEqual(payload["error"]["code"], "PLATFORM_PREFLIGHT")
            self.assertTrue(payload["error"]["message"])
        # DL-10 volume probes are dispatched and fail closed before any container.
        proc = subprocess.run(
            [str(installer), "platform", "volumes"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, cwd=str(ROOT), timeout=15,
        )
        self.assertEqual(proc.returncode, 2, proc.stderr)
        payload = json.loads(proc.stderr)
        self.assertEqual(payload["error"]["code"], "PLATFORM_PREFLIGHT")
        self.assertNotIn("unknown platform action", proc.stderr)
        self.assertNotIn("VOLUME_DENIED", proc.stderr)
        rendered = runpy.run_path(str(ROOT / "scripts" / "deploy_local" / "build.py"))["render"]()
        text = installer.read_text(encoding="utf-8")
        self.assertEqual(text, rendered)
        self.assertIn("dl_engine_snapshot", rendered)
        self.assertIn("dl_engine_check", rendered)
        self.assertNotIn("_dl_docker", rendered)
        self.assertNotIn("_dl_assert_engine_pin", rendered)
        self.assertLess(rendered.find("dl_engine_snapshot()"), rendered.find('main "$1"'))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            daemon_file = root / "daemon.id"
            daemon_file.write_text("daemon-A", encoding="utf-8")
            fake = bin_dir / "docker"
            fake.write_text(
                f"""#!/usr/bin/env python3
import json, pathlib, sys
args = sys.argv[1:]
if "--host" in args:
    i = args.index("--host")
    args = args[:i] + args[i+2:]
daemon = pathlib.Path({str(daemon_file)!r}).read_text().strip()
if args[:2] == ["context", "inspect"] or args[:1] == ["context"]:
    print(json.dumps([{{"Name": "default", "Endpoints": {{"docker": {{"Host": "unix:///var/run/docker.sock"}}}}}}]))
elif "info" in args:
    print(json.dumps({{"ID": daemon, "ServerAPIVersion": "1.47", "SecurityOptions": ["name=seccomp"], "OSType": "linux", "OperatingSystem": "OrbStack"}}))
elif "version" in args:
    print("1.47")
elif "image" in args and "inspect" in args:
    print("[]")
elif "status" in args:
    print("Running")
elif "nslookup" in args:
    print("ok")
else:
    print("ok")
""",
                encoding="utf-8",
            )
            fake.chmod(0o755)
            (bin_dir / "orbctl").write_text("#!/bin/sh\necho Running\n", encoding="utf-8")
            (bin_dir / "orbctl").chmod(0o755)
            env = dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ["PATH"], MEGA2_DEPLOY_PULL_POLICY="never")
            snap = None
            proc = subprocess.run(
                [str(installer), "platform", "snapshot", "--dry-run"],
                env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, cwd=str(ROOT), timeout=20,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["DaemonID"], "daemon-A")
            snap = proc.stdout
            check = subprocess.run(
                [str(installer), "platform", "check"],
                env=env, input=snap, capture_output=True, text=True, cwd=str(ROOT), timeout=20,
            )
            self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
            self.assertTrue(json.loads(check.stdout).get("verified"))
            daemon_file.write_text("daemon-B", encoding="utf-8")
            drift = subprocess.run(
                [str(installer), "platform", "check"],
                env=env, input=snap, capture_output=True, text=True, cwd=str(ROOT), timeout=20,
            )
            self.assertEqual(drift.returncode, 2, drift.stdout + drift.stderr)
            self.assertEqual(json.loads(drift.stderr)["error"]["code"], "ENGINE_DRIFT")

    def test_parse_dropin_paths_systemd_255_c_quoted_and_legacy(self):
        from deploy_local.py import platform_probe as probe

        quoted = (
            'DropInPaths="/etc/systemd/system/'
            'var-lib-dl\\\\x2dp6\\\\x2dlvm-s5\\\\x2dlin-postgres.mount.d/'
            '99-mega2-freeze.conf"'
        )
        self.assertEqual(
            probe.parse_dropin_paths(quoted),
            [
                "/etc/systemd/system/"
                "var-lib-dl\\x2dp6\\x2dlvm-s5\\x2dlin-postgres.mount.d/"
                "99-mega2-freeze.conf"
            ],
        )
        mixed = (
            'DropInPaths="/etc/systemd/system/foo\\\\x2dbar.mount.d/99-a.conf" '
            '/run/systemd/system/foo\\x2dbar.mount.d/10-vol.conf'
        )
        self.assertEqual(
            probe.parse_dropin_paths(mixed),
            [
                "/etc/systemd/system/foo\\x2dbar.mount.d/99-a.conf",
                "/run/systemd/system/foo\\x2dbar.mount.d/10-vol.conf",
            ],
        )
        legacy = 'DropInPaths=/etc/systemd/system/var-lib-dl\\x2dp6.mount.d/99.conf'
        self.assertEqual(
            probe.parse_dropin_paths(legacy),
            ["/etc/systemd/system/var-lib-dl\\x2dp6.mount.d/99.conf"],
        )
        with self.assertRaises(ValueError):
            probe.parse_dropin_paths('DropInPaths="/etc/systemd/system/unterminated.conf')
        with self.assertRaises(ValueError):
            probe.parse_dropin_paths('DropInPaths=/a.conf\nDropInPaths=/b.conf')
