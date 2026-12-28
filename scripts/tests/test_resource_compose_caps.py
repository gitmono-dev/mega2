import io
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import platform_probe as p
from deploy_local.py import app

ROOT = Path(__file__).resolve().parents[2]


_UPGRADE_JOBS = {
    "mega2-data-migrate": {"image": "genedna/mega2:latest"},
    "mega2-snowflake-cutover": {"image": "genedna/mega2:latest", "profiles": ["upgrade"]},
}


class Resources(unittest.TestCase):
    def refuse(self, code, fn, *args, **kwargs):
        with self.assertRaises(p.Refusal) as raised:
            fn(*args, **kwargs)
        self.assertEqual(raised.exception.code, code)
        self.assertTrue(str(raised.exception))
        return raised.exception

    def test_dl59_limits(self):
        self.assertEqual(p.budget(10, 20, 30, [60, 61, 62], 60), (60, 60))
        for values in ([59, 60, 60], [60, 59, 60], [60, 60, 59], [0, 60], [-5, 60]):
            self.refuse("RESOURCE_EXHAUSTED", p.budget, 10, 20, 30, values, 60)
        for free_val in (59, 0):
            self.refuse("RESOURCE_EXHAUSTED", p.budget, 10, 20, 30, [60], free_val)
        for bad_args in ((0, 20, 30, [60], 60), (10, True, 30, [60], 60), (10, 20, 30, [60], -1)):
            self.refuse("PLATFORM_PREFLIGHT", p.budget, *bad_args)

    def test_dl59_compose_fixture(self):
        caps = self.compose()
        self.assertEqual(caps["version"], "2.24.4")
        self.assertTrue(caps["override"])
        self.assertTrue(caps["up"]["pull"])
        self.assertTrue(caps["run"]["pull"])
        self.assertTrue(caps["up"]["no_start"] and caps["up"]["no_deps"])
        self.assertTrue(caps["run"]["no_deps"])
        self.assertEqual(caps["pull_policy"], "never")

    def test_dl59_real_compose_probe(self):
        # Non-stub check against real Docker Compose CLI when installed (never skipped).
        docker_bin = shutil.which("docker")
        self.assertIsNotNone(docker_bin, "docker CLI must be installed for real Compose capability probe")
        caps = p.compose_caps()
        self.assertTrue(caps["override"])
        self.assertEqual(caps["pull_policy"], "never")
        self.assertTrue(caps["up"]["no_deps"])
        self.assertTrue(caps["run"]["no_deps"])
        self.assertTrue(caps["up"]["pull"])
        self.assertTrue(caps["run"]["pull"])
        self.assertTrue(caps["pull_override"])

    def test_dl59_hybrid_memory_controllers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            membership = root / "membership"
            membership.write_text("0::/slice/task\n4:cpu,memory:/slice/task\n")
            for tree, cap, usage in (("memory", "memory.limit_in_bytes", "memory.usage_in_bytes"),
                                     ("unified", "memory.max", "memory.current")):
                leaf = root / tree / "slice/task"
                leaf.mkdir(parents=True)
                for index, path in enumerate((leaf, leaf.parent)):
                    (path / cap).write_text("100")
                    (path / usage).write_text(str(10 + index))
            self.assertEqual(p.cgroup_remaining(root, membership), [90, 89, 90, 89])
            for path in (leaf, leaf.parent):
                (path / "memory.max").unlink()
            self.assertEqual(p.cgroup_remaining(root, membership), [90, 89])
            (root / "memory/slice/task/memory.limit_in_bytes").unlink()
            self.refuse("PLATFORM_PREFLIGHT", p.cgroup_remaining, root, membership)

    def test_dl59_docker_only_orbstack(self):
        base = self._darwin_run([])
        request = dict(self._budget_request([], "never"), online=False)
        def run(args, **kwargs):
            if args[:2] == ["orbctl", "run"]:
                raise p.Refusal("PLATFORM_PREFLIGHT", "machine not found")
            return base(args, **kwargs)
        result = p.resources(self._engine(run), request)
        self.assertIn("Docker MemTotal", " ".join(result["warnings"]))
        self.refuse("RESOURCE_EXHAUSTED", p.resources, self._engine(run),
                    dict(request, working_bytes=10**9))
        def low(args, **kwargs):
            if args[:2] == ["orbctl", "run"]:
                return "MemAvailable: 0 kB"
            return base(args, **kwargs)
        self.refuse("RESOURCE_EXHAUSTED", p.resources, self._engine(low), request)

    def test_dl59_nested_cgroup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "child").mkdir()
            (root / "membership").write_text("0::/child")
            (root / "child/memory.max").write_text("max")
            (root / "memory.max").write_text("1000")
            (root / "memory.current").write_text("900")
            self.assertEqual(p.cgroup_remaining(root, root / "membership"), [100])
            # At/over cgroup limit yields <= 0 headroom, which budget classifies as RESOURCE_EXHAUSTED.
            (root / "memory.current").write_text("1000")
            rem = p.cgroup_remaining(root, root / "membership")
            self.assertEqual(rem, [0])
            self.refuse("RESOURCE_EXHAUSTED", p.budget, 10, 20, 30, rem, 60)
            (root / "membership").write_text("0::/child")
            (root / "child/memory.max").unlink()
            (root / "child").rmdir()
            (root / "memory.max").write_text("max")
            err = self.refuse("PLATFORM_PREFLIGHT", p.cgroup_remaining, root, root / "membership")
            self.assertIn("cgroup", str(err))
            (root / "membership").write_text("0::/")
            (root / "memory.max").unlink()
            self.assertEqual(p.cgroup_remaining(root, root / "membership"), [])

    def test_dl59_tools(self):
        warnings = p.warnings("external", lambda name: None)
        self.assertEqual(len(warnings), 4)
        self.assertTrue(all(item.startswith("diagnostics degraded: ") for item in warnings))
        self.assertEqual(p.warnings("local", lambda name: None), [])

    def compose(self, version="2.24.4", rendered=None, flags="--pull string always missing never", up_flags=None, run_flags=None):
        def run(args, **kwargs):
            if "version" in args:
                return version
            if "config" in args:
                self.assertIn("environment: !override {}", kwargs["data"])
                self.assertIn("env_file: !override []", kwargs["data"])
                return json.dumps({"services": {"probe": rendered or {"pull_policy": "never"}}})
            if "up" in args and up_flags is not None:
                return up_flags + " --policy --no-deps --no-start"
            if "run" in args and run_flags is not None:
                return run_flags + " --policy --no-deps --no-start"
            return flags + " --policy --no-deps --no-start"
        return p.compose_caps(run)

    def test_dl59_override_and_policy(self):
        for version in ["2.24.3", "2.24.4-rc1", "unknown"]:
            self.refuse("COMPOSE_UNSUPPORTED", self.compose, version)
        for bad in [{"pull_policy": "always"}, {"pull_policy": "never", "environment": {"BAD": "bad"}},
                    {"pull_policy": "never", "env_file": ["bad"]}]:
            self.refuse("COMPOSE_UNSUPPORTED", self.compose, rendered=bad)

        # Nonzero config exit (e.g. unknown tag !override) must raise COMPOSE_UNSUPPORTED, not PLATFORM_PREFLIGHT.
        def bad_override_run(args, **kwargs):
            if "version" in args:
                return "2.24.4"
            if "config" in args:
                raise p.Refusal("PLATFORM_PREFLIGHT", "probe failed: docker")
            return "--pull string always missing never --policy --no-deps --no-start"
        self.refuse("COMPOSE_UNSUPPORTED", p.compose_caps, bad_override_run)

        caps = self.compose()
        self.assertTrue(caps["policy"])
        for action in ("up", "run"):
            self.assertEqual(p.local_args(caps, action, ["--pull=always", "svc"]), ["--pull", "never", "svc"])
            self.assertEqual(p.local_args(self.compose(flags=""), action, ["--pull", "always", "svc"]), ["svc"])
        # Independent up vs run pull capability decisions.
        split_caps = self.compose(up_flags="", run_flags="--pull string always missing never")
        self.assertEqual(p.local_args(split_caps, "up", ["--pull=always", "svc"]), ["svc"])
        self.assertEqual(p.local_args(split_caps, "run", ["--pull=always", "svc"]), ["--pull", "never", "svc"])

    def test_dl59_dry(self):
        calls = []
        def run(args, **kwargs):
            calls.append(args)
            if "context" in args:
                return '[{"Endpoints":{"docker":{"Host":"unix:///x"}}}]'
            return json.dumps(dict(ID="one", ServerAPIVersion="1.47", OSType="linux", OperatingSystem="OrbStack", SecurityOptions=[], MemTotal=10**9))
        engine = p.Engine(run, "Darwin", {}, dry=True)
        snap = engine.preflight()
        self.refuse("ENGINE_DRIFT", engine.mutate, snap, ["run"])
        res_out = p.resources(engine, {"storage": "/tmp", "oci.max_upload_chunk_bytes": 1, "working_bytes": 1, "generation_bytes": 1})
        self.assertEqual(res_out["deferred"], ["compose", "resources", "containers"])
        self.assertEqual(res_out["engine"]["DaemonID"], "one")
        # Also test dispatch('compose', ..., dry=True) directly.
        orig_engine_cls = p.Engine
        try:
            p.Engine = lambda dry=False: orig_engine_cls(run, "Darwin", {}, dry=dry)
            comp_out = p.dispatch("compose", {}, dry=True)
            self.assertEqual(comp_out["deferred"], ["compose", "resources", "containers"])
            res_disp = p.dispatch("resources", {"storage": "/tmp"}, dry=True)
            self.assertEqual(res_disp["deferred"], ["compose", "resources", "containers"])
        finally:
            p.Engine = orig_engine_cls
        joined = " ".join(" ".join(c) for c in calls)
        for forbidden in ("compose", "run", "orbctl", "vm_stat", "buildx"):
            self.assertNotIn(forbidden, joined)

    def test_dl59_darwin_order_rejects_compose_before_container(self):
        calls = []

        def run(args, **kwargs):
            calls.append(args)
            if "context" in args:
                return '[{"Name":"default","Endpoints":{"docker":{"Host":"unix:///x"}}}]'
            if "info" in args:
                return json.dumps(dict(ID="one", ServerAPIVersion="1.47", OSType="linux", OperatingSystem="OrbStack", SecurityOptions=[], MemTotal=10**10))
            if "compose" in args and "version" in args:
                return "2.24.3"
            if "status" in args:
                return "Running"
            return "id"

        engine = p.Engine(run, "Darwin", {})
        self.refuse(
            "COMPOSE_UNSUPPORTED",
            p.resources,
            engine,
            {"storage": "/tmp", "oci.max_upload_chunk_bytes": 1, "working_bytes": 1, "generation_bytes": 1},
        )
        self.assertFalse(any("run" in a for a in calls))
        self.assertFalse(any("busybox:1.36" in a for a in calls))

    def test_dl59_digest_selection(self):
        a, b = ["sha256:" + c * 64 for c in "ab"]
        body = {"manifests": [{"platform": {"os": "linux", "architecture": "amd64"}, "digest": b}]}
        self.assertEqual(p.digests(a, body, "linux/amd64"), {"index": a, "platform": b})
        self.refuse("PLATFORM_PREFLIGHT", p.digests, a, body, "linux/arm64")
        self.refuse("PLATFORM_PREFLIGHT", p.resolve_image, "example.org/a:b", "linux/amd64", lambda *a, **kw: "", lambda *a: None)

    def test_dl59_wizard_resources_warnings_digests_and_pull_argv(self):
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
            docker_log = root / "docker.log"
            dig = "sha256:" + "a" * 64
            plat_dig = "sha256:" + "b" * 64

            (bin_dir / "docker").write_text(
                f"""#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
pathlib.Path({str(docker_log)!r}).open("a").write(" ".join(args) + "\\n")
if "--host" in args:
    i = args.index("--host")
    args = args[:i] + args[i+2:]
if args[:1] == ["context"]:
    print(json.dumps([{{"Name": "default", "Endpoints": {{"docker": {{"Host": "unix:///var/run/docker.sock"}}}}}}]))
elif args[:1] == ["info"]:
    print(json.dumps({{"ID": "d1", "ServerAPIVersion": "1.47", "SecurityOptions": ["name=seccomp"], "OSType": "linux", "OperatingSystem": "OrbStack", "MemTotal": 10**11}}))
elif args[:1] == ["version"]:
    print("27.0.0")
elif args[:2] == ["compose", "version"]:
    print("2.24.4")
elif "compose" in args and "config" in args and "--format" in args:
    if "--no-env-resolution" in args:
        print(json.dumps({{"services": {{"probe": {{"pull_policy": "never"}}}}}}))
    else:
        img = os.environ.get("FAKE_IMAGE", "genedna/mega2:latest")
        jobs = {_UPGRADE_JOBS!r} if "upgrade" in args else {{}}
        for job in jobs.values():
            job["image"] = img
        print(json.dumps({{"services": {{
            **jobs,
            "postgres": {{"image": img, "environment": {{}}}},
            "redis": {{"image": img, "environment": {{}}}},
            "rustfs": {{"image": img, "environment": {{}}}},
            "rustfs-init": {{"image": img, "environment": {{}}}},
            "mega2": {{"image": img, "environment": {{}}}}
        }}}}))
elif "compose" in args and "--help" in args:
    if os.environ.get("FAKE_NO_UP_PULL") == "1" and "up" in args:
        print("--no-deps --no-start")
    else:
        print("--pull string always missing never --policy --no-deps --no-start")
elif args[:3] == ["buildx", "imagetools", "inspect"] or args[:2] == ["manifest", "inspect"]:
    if os.environ.get("FAKE_FAIL_RESOLVE") == "1":
        sys.stderr.write("resolver disabled\\n")
        sys.exit(1)
    if "--raw" in args:
        print(json.dumps({{"manifests": [{{"platform": {{"os": "linux", "architecture": "amd64"}}, "digest": {plat_dig!r}}}, {{"platform": {{"os": "linux", "architecture": "arm64"}}, "digest": {plat_dig!r}}}]}}))
    else:
        print("Digest: " + {dig!r})
else:
    print("ok")
""",
                encoding="utf-8",
            )
            (bin_dir / "docker").chmod(0o755)
            for tool in ("ss", "lsof", "ifconfig"):
                tpath = bin_dir / tool
                tpath.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                tpath.chmod(0o755)
            (bin_dir / "orbctl").write_text("#!/bin/sh\nif [ \"$1\" = \"status\" ]; then echo Running; else echo 'MemAvailable: 10485760 kB'; fi\n", encoding="utf-8")
            (bin_dir / "orbctl").chmod(0o755)
            for sys_tool in ("awk", "basename", "bash", "cat", "chmod", "cp", "curl", "date", "dirname", "env", "grep", "head", "id", "mkdir", "mktemp", "mv", "openssl", "printf", "rm", "sed", "sh", "sleep", "sort", "stat", "tail", "touch", "tr", "uname", "uniq", "vm_stat", "wc"):
                found = shutil.which(sys_tool)
                if found and not (bin_dir / sys_tool).exists():
                    (bin_dir / sys_tool).symlink_to(found)
            bash_bin = shutil.which("bash") or "/bin/bash"
            py_bin = shutil.which("python3")
            (bin_dir / "python3").symlink_to(py_bin)

            base_sh = f"""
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
AUTHORITY_ROOT="{gw_dir}"
RECREATE=0
PLATFORM="linux"
HOST_OS="linux"
MODE="storage"
ACCESS="external"
BIND_IP="127.0.0.1"
DOMAIN=""
GW_WEB=8443
GW_GIT=9443
GW_S3=10443
GW_SSH=""
VOLUME_ACTION="keep"
VOL_DIR_POSTGRES=""
VOL_DIR_RUSTFS=""
VOL_DIR_REDIS=""
VOL_DIR_MEGA2=""
ARTIFACTS_ENABLED="true"
OCI_ENABLED="true"
OCI_MAX_UPLOAD=1024
IMAGE_MEGA2="genedna/mega2:latest"
PORT_POSTGRES=15433
PORT_MEGA2=9000
PORT_WEB=7001
PORT_COLLAB=7002
PORT_REDIS=16380
PORT_RUSTFS=29000
DEPLOY_PULL_POLICY="${{TEST_PULL_POLICY:-always}}"
ENGINE_SNAPSHOT='{{"endpoint":"unix:///var/run/docker.sock","DaemonID":"d1","ServerAPIVersion":"1.47","mode":"rootful"}}'
ENGINE_ENDPOINT="unix:///var/run/docker.sock"
tui_keep_log() {{ :; }}
tui_stepper() {{ :; }}
tui_task_start() {{ :; }}
tui_task_end() {{ :; }}
tui_run() {{ "$@"; }}
ui_warn() {{ echo "UI_WARN:$2" >&2; }}
die() {{ echo "DIED:$1" >&2; exit 2; }}
make_py_runtime
(umask 077; cp "{ROOT / 'linux-storage-only-compose.yml'}" "$TMP_DIR/config.json" 2>/dev/null || true)
run_python_code 'import json, sys; json.dump({{"services": {{"mega2": {{}}}}}}, open(sys.argv[1], "w"))' "$TMP_DIR/config.json"
run_builder() {{ echo "changed"; }}
cat >"$TMP_DIR/override.yml" <<'YAML'
services:
  mega2:
    environment: {{}}
YAML
dl29_resolve_tls() {{ return 0; }}
eval "$(declare -f dl29_run_tls_gateway | sed '1s/^dl29_run_tls_gateway/_orig_dl29_run_tls_gateway/')"
dl29_run_tls_gateway() {{
  if [[ "${{1:-}}" == "prune-releases" ]]; then
    return 0
  fi
  _orig_dl29_run_tls_gateway "$@"
}}
dl06_validate_scope_evidence() {{ return 0; }}
reset_builder_env() {{ :; }}
dl08_cedar_install_guard() {{ :; }}
dl06_stamp_scope_labels() {{ :; }}
dl06_verify_final_labels() {{ return 0; }}
dl06_orb_dns_probe() {{ return 0; }}
dl06_write_scope_evidence() {{ :; }}
dlwb_prepare_override() {{ DLWB_OVERRIDE_FILE="$TMP_DIR/dlwb-override.yml"; printf 'services: {{}}\n' > "$DLWB_OVERRIDE_FILE"; }}
dl07_backup_publication() {{ :; }}
dl07_restore_publication() {{ :; }}
dl07_verify_compose_stage() {{ return 0; }}
prepare_host_volume_dirs() {{ :; }}
remove_our_gateway() {{ :; }}
curl() {{ printf '%s\\n' '{{"paths":{{"/api/v1/repos/{{repo}}/artifacts/":{{}}}}}}'; }}
eval "$(declare -f run_py | sed '1s/^run_py/_orig_run_py/')"
run_py() {{
  if [[ "${{1:-}}" == "gateway" ]]; then
    printf '{{"services":{{}}}}\\n' > "$3"
    return 0
  fi
  if [[ "${{1:-}}" == "audit-bindings" ]]; then
    return 0
  fi
  _orig_run_py "$@"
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
start_gateway() {{ :; }}
check_health() {{ :; }}
print_install_summary() {{ :; }}
# Simulated engine without a manifest or authority container.
dl15_precheck_write() {{ return 0; }}
dl15_run_guarded() {{ shift; "$@"; }}
dl15_authority_override_path() {{ return 1; }}
apply_stack
"""
            env1 = dict(os.environ, PATH=str(bin_dir), TMPDIR=str(tmp_work), MEGA2_DEPLOY_LANG="en",
                        DL_WORKING_BYTES="1024", DL_GENERATION_BYTES=str(10**16))
            p1 = subprocess.run([bash_bin, "-c", base_sh], env=env1, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
            self.assertEqual(p1.returncode, 2, p1.stdout + p1.stderr)
            self.assertIn("RESOURCE_EXHAUSTED", p1.stderr)
            self.assertFalse((gw_dir / "deploy-local.compose.yml").exists())
            self.assertNotIn(" up -d ", docker_log.read_text(encoding="utf-8") if docker_log.exists() else "")

            env2 = dict(os.environ, HOME=str(root), PATH=str(bin_dir), TMPDIR=str(tmp_work), MEGA2_DEPLOY_LANG="en",
                        DL_WORKING_BYTES="10", DL_GENERATION_BYTES="30", FAKE_FAIL_RESOLVE="1",
                        FAKE_IMAGE="127.0.0.1:1/test/mega2:latest", TEST_PULL_POLICY="always")
            p2 = subprocess.run([bash_bin, "-c", base_sh], env=env2, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
            self.assertEqual(p2.returncode, 2, p2.stdout + p2.stderr)
            self.assertIn("online pull blocked", p2.stderr)
            self.assertFalse((gw_dir / "deploy-local.compose.yml").exists())

            class FakeEngine:
                dry = False
                system = os.uname().sysname
                info = {"MemTotal": 10**11}
                def snapshot(self):
                    return p.Snapshot("unix:///var/run/docker.sock", "d1", "1.47", "rootful")
                def preflight(self, expected=None):
                    return self.snapshot()
                def run(self, args, **kwargs):
                    with docker_log.open("a", encoding="utf-8") as fh:
                        fh.write(" ".join(args) + "\n")
                    if args[:1] == ["vm_stat"]:
                        return "Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free: 100000.\n"
                    if args[:2] == ["orbctl", "status"]:
                        return "Running"
                    if args[:2] == ["orbctl", "run"]:
                        return "MemAvailable: 10485760 kB\n"
                    if "compose" in args and "version" in args:
                        return "2.24.4"
                    if "compose" in args and "config" in args:
                        return json.dumps({"services": {"probe": {"pull_policy": "never"}}})
                    if "compose" in args and "--help" in args:
                        if os.environ.get("FAKE_NO_UP_PULL") == "1" and "up" in args:
                            return "--no-deps --no-start"
                        return "--pull string always missing never --policy --no-deps --no-start"
                    if "buildx" in args:
                        if "--raw" in args:
                            return json.dumps({"manifests": [{"platform": {"os": "linux", "architecture": "amd64"}, "digest": plat_dig}]})
                        return "Digest: " + dig
                    return ""
            req_ok = {
                "oci.max_upload_chunk_bytes": 10,
                "working_bytes": 10,
                "generation_bytes": 30,
                "storage": str(root),
                "access.scope": "external",
                "online": True,
                "images": ["genedna/mega2:latest"],
                "platform": "linux/amd64",
            }
            res_ok = p.resources(FakeEngine(), req_ok)
            self.assertEqual(res_ok["digests"]["genedna/mega2:latest"]["index"], dig)
            self.assertEqual(p.local_args(res_ok["compose"], "up", ["--pull", "always", "mega2"]), ["--pull", "never", "mega2"])

            docker_log.write_text("", encoding="utf-8")
            sh_argv = base_sh.replace(
                "apply_stack",
                f"""dl_resources() {{
  PATH="{bin_dir}" "{py_bin}" -I -B -c '
import json, sys
sys.path.insert(0, "{ROOT / "scripts"}")
from deploy_local.py import platform_probe as p
req = json.load(sys.stdin)
out = {{
    "engine": {{"endpoint":"unix:///var/run/docker.sock","DaemonID":"d1","ServerAPIVersion":"1.47","mode":"rootful"}},
    "warnings": p.warnings(req["access.scope"]),
    "compose": {{"version":"2.24.4","override":True,"pull_policy":"never","policy":True,"up":{{"pull":False,"no_start":True,"no_deps":True}},"run":{{"pull":True,"no_start":True,"no_deps":True}}}},
    "digests": {{img: {{"index": "{dig}", "platform": "{plat_dig}"}} for img in req.get("images", [])}},
}}
print(json.dumps(out))
'
}}
apply_stack""",
            )
            env3 = dict(os.environ, PATH=str(bin_dir), TMPDIR=str(tmp_work), MEGA2_DEPLOY_LANG="en",
                        TEST_PULL_POLICY="never", DL_WORKING_BYTES="10", DL_GENERATION_BYTES="30")
            p3 = subprocess.run([bash_bin, "-c", sh_argv], env=env3, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
            self.assertEqual(p3.returncode, 0, p3.stdout + p3.stderr)
            self.assertIn("UI_WARN:diagnostics degraded: ip", p3.stderr)
            deployed = json.loads((gw_dir / "deploy-local.compose.yml").read_text(encoding="utf-8"))
            self.assertIn(dig, deployed["services"]["mega2"]["image"])
            up_lines = [ln for ln in docker_log.read_text(encoding="utf-8").splitlines() if " up -d " in ln]
            self.assertTrue(up_lines, docker_log.read_text(encoding="utf-8"))
            self.assertNotIn("--pull", up_lines[0])

    def _wizard_case(self, extra_env, compose_version="2.24.4", override_ok=True):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        bin_dir = root / "bin"
        bin_dir.mkdir()
        state_dir = root / "state"
        state_dir.mkdir()
        gw_dir = state_dir / "secrets" / "proj"
        gw_dir.mkdir(parents=True, mode=0o700)
        tmp_work = root / "tmpwork"
        tmp_work.mkdir(mode=0o700)
        docker_log = root / "docker.log"
        (bin_dir / "docker").write_text(
            f"""#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
pathlib.Path({str(docker_log)!r}).open("a").write(" ".join(args) + "\\n")
if "--host" in args:
    i = args.index("--host")
    args = args[:i] + args[i+2:]
if args[:1] == ["context"]:
    print(json.dumps([{{"Name": "default", "Endpoints": {{"docker": {{"Host": "unix:///var/run/docker.sock"}}}}}}]))
elif args[:1] == ["info"]:
    print(json.dumps({{"ID": "d1", "ServerAPIVersion": "1.47", "SecurityOptions": ["name=seccomp"], "OSType": "linux", "OperatingSystem": "OrbStack", "MemTotal": 10**11}}))
elif args[:1] == ["version"]:
    print("27.0.0")
elif args[:2] == ["compose", "version"]:
    print({compose_version!r})
elif "--profile" in args and "upgrade" in args and "config" in args:
    jobs = {_UPGRADE_JOBS!r}
    jobs.pop(os.environ.get("FAKE_MISSING_JOB"), None)
    print(json.dumps({{"services": jobs}}))
elif "compose" in args and "config" in args:
    if {str(not override_ok)}:
        sys.stderr.write("unknown tag !override\\n")
        sys.exit(1)
    print(json.dumps({{"services": {{"probe": {{"pull_policy": "never"}}, "mega2": {{"image": "genedna/mega2:latest"}}}}}}))
elif "compose" in args and "--help" in args:
    print("--pull string always missing never --policy --no-deps --no-start")
else:
    print("ok")
""",
            encoding="utf-8",
        )
        (bin_dir / "docker").chmod(0o755)
        for tool in ("ss", "lsof", "ifconfig"):
            tpath = bin_dir / tool
            tpath.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            tpath.chmod(0o755)
        (bin_dir / "orbctl").write_text("#!/bin/sh\nif [ \"$1\" = \"status\" ]; then echo Running; else echo 'MemAvailable: 10485760 kB'; fi\n", encoding="utf-8")
        (bin_dir / "orbctl").chmod(0o755)
        for sys_tool in ("awk", "basename", "bash", "cat", "chmod", "cp", "curl", "date", "dirname", "env", "grep", "head", "id", "mkdir", "mktemp", "mv", "openssl", "printf", "rm", "sed", "sh", "sleep", "sort", "stat", "tail", "touch", "tr", "uname", "uniq", "vm_stat", "wc"):
            found = shutil.which(sys_tool)
            if found and not (bin_dir / sys_tool).exists():
                (bin_dir / sys_tool).symlink_to(found)
        (bin_dir / "python3").symlink_to(shutil.which("python3"))
        script = f"""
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
HOST_OS="linux"
MODE="storage"
ACCESS="local"
PORT_MEGA2="9000"
VOLUME_ACTION="keep"
ENGINE_SNAPSHOT='{{"endpoint":"unix:///var/run/docker.sock","DaemonID":"d1","ServerAPIVersion":"1.47","mode":"rootful"}}'
ENGINE_ENDPOINT="unix:///var/run/docker.sock"
tui_keep_log() {{ :; }}
tui_stepper() {{ :; }}
tui_task_start() {{ :; }}
tui_task_end() {{ :; }}
tui_run() {{ "$@"; }}
ui_warn() {{ echo "UI_WARN:$2" >&2; }}
die() {{ echo "DIED:$1" >&2; exit 2; }}
make_py_runtime
dl29_resolve_tls() {{ return 0; }}
eval "$(declare -f dl29_run_tls_gateway | sed '1s/^dl29_run_tls_gateway/_orig_dl29_run_tls_gateway/')"
dl29_run_tls_gateway() {{
  if [[ "${{1:-}}" == "prune-releases" ]]; then
    return 0
  fi
  _orig_dl29_run_tls_gateway "$@"
}}
dl06_validate_scope_evidence() {{ return 0; }}
# Simulated engine without a manifest or authority container.
dl15_precheck_write() {{ return 0; }}
dl15_run_guarded() {{ shift; "$@"; }}
dl15_authority_override_path() {{ return 1; }}
apply_stack
"""
        env = dict(os.environ, PATH=str(bin_dir), TMPDIR=str(tmp_work), MEGA2_DEPLOY_LANG="en", **extra_env)
        proc = subprocess.run([shutil.which("bash") or "/bin/bash", "-c", script], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
        return proc, gw_dir, docker_log

    def test_upgrade_jobs_required_before_install_lock(self):
        for missing in _UPGRADE_JOBS:
            with self.subTest(missing=missing):
                proc, gw_dir, docker_log = self._wizard_case({"FAKE_MISSING_JOB": missing})
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertIn("upgrade jobs", proc.stderr)
                self.assertFalse((gw_dir / "install.lock").exists())
                log = docker_log.read_text(encoding="utf-8")
                self.assertNotIn("down -v", log)
                self.assertNotIn(" up -d", log)

    def test_dl59_insufficient_ram_zero_lock(self):
        proc, gw_dir, docker_log = self._wizard_case({"DL_WORKING_BYTES": str(10**16), "DL_GENERATION_BYTES": "30"})
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("RESOURCE_EXHAUSTED", proc.stderr)
        self.assertFalse((gw_dir / "install.lock").exists())
        self.assertFalse((gw_dir / "deploy-local.compose.yml").exists())
        log = docker_log.read_text(encoding="utf-8") if docker_log.exists() else ""
        self.assertNotIn("down -v", log)
        self.assertNotIn(" up -d", log)

    def test_dl59_insufficient_disk_zero_lock(self):
        proc, gw_dir, docker_log = self._wizard_case({"DL_WORKING_BYTES": "10", "DL_GENERATION_BYTES": str(10**16)})
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("RESOURCE_EXHAUSTED", proc.stderr)
        self.assertFalse((gw_dir / "install.lock").exists())
        self.assertFalse((gw_dir / "deploy-local.compose.yml").exists())
        log = docker_log.read_text(encoding="utf-8") if docker_log.exists() else ""
        self.assertNotIn("down -v", log)
        self.assertNotIn(" up -d", log)

    def test_dl59_compose_unsupported_before_writes(self):
        proc, gw_dir, docker_log = self._wizard_case({"DL_WORKING_BYTES": "10", "DL_GENERATION_BYTES": "30"}, compose_version="2.24.3")
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("COMPOSE_UNSUPPORTED", proc.stderr)
        self.assertFalse((gw_dir / "install.lock").exists())
        log = docker_log.read_text(encoding="utf-8") if docker_log.exists() else ""
        self.assertNotIn(" run --rm", log)
        self.assertNotIn("busybox:1.36", log)
        proc2, gw_dir2, docker_log2 = self._wizard_case({"DL_WORKING_BYTES": "10", "DL_GENERATION_BYTES": "30"}, override_ok=False)
        self.assertEqual(proc2.returncode, 2, proc2.stdout + proc2.stderr)
        self.assertIn("COMPOSE_UNSUPPORTED", proc2.stderr)
        self.assertFalse((gw_dir2 / "install.lock").exists())
        log2 = docker_log2.read_text(encoding="utf-8") if docker_log2.exists() else ""
        self.assertNotIn(" run --rm", log2)
        self.assertNotIn("busybox:1.36", log2)

    def test_dl59_cli_wiring(self):
        bootstrap = ROOT / "scripts" / "deploy_local" / "py" / "_bootstrap.py"
        installer = ROOT / "deploy-local.sh"
        for cmd in (
            [sys.executable, "-I", "-B", str(bootstrap), "platform-preflight"],
            [str(installer), "platform-preflight"],
            [str(installer), "platform"],
        ):
            proc = subprocess.run(cmd, capture_output=True, text=True, cwd=str(ROOT), input="", timeout=15)
            self.assertEqual(proc.returncode, 2, proc.stderr)
            payload = json.loads(proc.stderr)
            self.assertEqual(payload["error"]["code"], "PLATFORM_PREFLIGHT")
            self.assertTrue(payload["error"]["message"])
        rendered = runpy.run_path(str(ROOT / "scripts" / "deploy_local" / "build.py"))["render"]()
        text = installer.read_text(encoding="utf-8")
        self.assertEqual(text, rendered)
        self.assertIn("run_py platform compose", rendered)
        self.assertIn("dl_resources()", rendered)
        self.assertIn("platform-preflight", rendered)
        self.assertLess(rendered.find("dl_compose_caps()"), rendered.find('main "$1"'))
        wizard = (ROOT / "scripts" / "deploy_local" / "sh_10_wizard.sh").read_text(encoding="utf-8")
        self.assertIn("dl_compose_caps", wizard)
        self.assertIn("dl_resources <", wizard)
        apply_idx = wizard.find("apply_stack()")
        lock_idx = wizard.find('init-install-lock --gateway-dir "$GATEWAY_DIR" --install-lock "$GATEWAY_DIR/install.lock"', apply_idx)
        caps_idx = wizard.find("_dl_apply_compose_and_budget", apply_idx)
        self.assertGreater(caps_idx, apply_idx)
        self.assertLess(caps_idx, lock_idx)
        resources_idx = wizard.find("_dl_pin_rendered_digests", apply_idx)
        self.assertGreater(resources_idx, apply_idx)

    def _engine(self, run, system="Darwin"):
        return p.Engine(run, system, {"MEGA2_DEPLOY_HOST_OS": system})

    def _darwin_run(self, images_present, resolve=True):
        dig = "sha256:" + "a" * 64
        plat = "sha256:" + "b" * 64

        def run(args, **kwargs):
            if "context" in args:
                return '[{"Name":"default","Endpoints":{"docker":{"Host":"unix:///x"}}}]'
            if "info" in args:
                return json.dumps(dict(ID="one", ServerAPIVersion="1.47", OSType="linux", OperatingSystem="OrbStack", SecurityOptions=[], MemTotal=10**11))
            if args[:1] == ["vm_stat"]:
                return "Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free: 100000.\n"
            if args[:2] == ["orbctl", "status"]:
                return "Running"
            if args[:2] == ["orbctl", "run"]:
                return "MemAvailable: 10485760 kB\n"
            if "image" in args and "inspect" in args:
                image = args[-1]
                if image in images_present:
                    return "[]"
                raise p.Refusal("PLATFORM_PREFLIGHT", "No such image: " + image)
            if "compose" in args and "version" in args:
                return "2.24.4"
            if "compose" in args and "config" in args:
                return json.dumps({"services": {"probe": {"pull_policy": "never"}}})
            if "compose" in args and "--help" in args:
                return "--pull string always missing never --policy --no-deps --no-start"
            if "buildx" in args or (len(args) >= 2 and args[:2] == ["docker", "manifest"]) or "manifest" in args:
                if not resolve:
                    raise p.Refusal("PLATFORM_PREFLIGHT", "manifest unknown")
                if "--raw" in args:
                    return json.dumps({"manifests": [{"platform": {"os": "linux", "architecture": "amd64"}, "digest": plat}]})
                return "Digest: " + dig
            if "run" in args or "pull" in args:
                return "cid"
            return ""

        run.dig = dig
        return run

    def _budget_request(self, images, policy):
        return {
            "oci.max_upload_chunk_bytes": 10,
            "working_bytes": 10,
            "generation_bytes": 30,
            "storage": "/tmp",
            "storages": ["/tmp"],
            "access.scope": "local",
            "online": True,
            "images": images,
            "platform": "linux/amd64",
            "pull_policy": policy,
        }

    def test_dl59_missing_keeps_local_dev_and_rebuilt_tags(self):
        dev = "genedna/mega2:dev-local"
        rebuilt = "genedna/mega2:latest"
        absent = "genedna/megaui:missing-tag"
        run = self._darwin_run({dev, rebuilt}, resolve=True)
        res = p.resources(self._engine(run), self._budget_request([dev, rebuilt, absent], "missing"))
        self.assertNotIn(dev, res["digests"])
        self.assertNotIn(rebuilt, res["digests"])
        self.assertEqual(res["digests"][absent]["index"], run.dig)
        self.assertEqual(res["local_images"], [dev, rebuilt])
        calls = []

        def run_record(args, **kwargs):
            calls.append(list(args))
            if "buildx" in args or "manifest" in args:
                raise p.Refusal("PLATFORM_PREFLIGHT", "manifest unknown")
            return run(args, **kwargs)

        res_local = p.resources(self._engine(run_record), self._budget_request([dev, rebuilt], "missing"))
        self.assertEqual(res_local["digests"], {})
        self.assertFalse(any("buildx" in c or "manifest" in c for c in calls))
        always = self._darwin_run({rebuilt}, resolve=True)
        pinned = p.resources(self._engine(always), self._budget_request([rebuilt], "always"))
        self.assertEqual(pinned["digests"][rebuilt]["index"], always.dig)

    def test_dl59_mixed_filesystem_budget(self):
        class St:
            def __init__(self, dev):
                self.st_dev = dev

        class Usage:
            def __init__(self, free):
                self.free = free

        def stat(path):
            text = str(path)
            if text.endswith("rustfs"):
                return St(1)
            if text.endswith("postgres"):
                return St(2)
            raise OSError(text)

        def usage(path):
            text = str(path)
            if text.endswith("rustfs"):
                return Usage(2147483648)
            if text.endswith("postgres"):
                return Usage(0)
            raise OSError(text)

        frees = p.storage_free_bytes(["/vol/rustfs", "/vol/postgres"], stat=stat, usage=usage)
        self.assertEqual(sorted(frees), [0, 2147483648])
        self.refuse("RESOURCE_EXHAUSTED", p.budget, 10, 20, 536870912, [10**12], 0)
        # Same bytes on one filesystem are measured once and can pass.
        def one_stat(path):
            return St(7)

        def one_usage(path):
            return Usage(2147483648)

        self.assertEqual(p.storage_free_bytes(["/vol/rustfs", "/vol/postgres"], stat=one_stat, usage=one_usage), [2147483648])

        def io_stat(path):
            text = str(path)
            if text == "/vol/postgres":
                return St(2)
            if text == "/vol":
                return St(1)
            raise FileNotFoundError(text)

        def io_usage(path):
            if str(path) == "/vol/postgres":
                raise OSError(5, "I/O error")
            if str(path) == "/vol":
                return Usage(2147483648)
            raise FileNotFoundError(str(path))

        err = self.refuse("PLATFORM_PREFLIGHT", p.storage_free_bytes, ["/vol/postgres"], stat=io_stat, usage=io_usage)
        self.assertIn("measurement", str(err))
        previous = os.environ.get("DL59_TEST_FS")
        previous_overrides = os.environ.get("DL59_TEST_FS_OVERRIDES")
        os.environ["DL59_TEST_FS"] = "1"
        os.environ["DL59_TEST_FS_OVERRIDES"] = json.dumps([{"path": "/data", "dev": 1, "free": 2147483648}])
        try:
            with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
                measured = p.storage_free_bytes([tmp])
                self.assertEqual(len(measured), 1)
                self.assertNotEqual(measured[0], 2147483648)
        finally:
            if previous is None:
                os.environ.pop("DL59_TEST_FS", None)
            else:
                os.environ["DL59_TEST_FS"] = previous
            if previous_overrides is None:
                os.environ.pop("DL59_TEST_FS_OVERRIDES", None)
            else:
                os.environ["DL59_TEST_FS_OVERRIDES"] = previous_overrides

    def test_dl59_mixed_filesystem_wizard_zero_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            state_dir = root / "state"
            state_dir.mkdir()
            gw_dir = state_dir / "secrets" / "proj"
            gw_dir.mkdir(parents=True, mode=0o700)
            rust = root / "rustfs"
            pg = root / "postgres"
            rust.mkdir()
            pg.mkdir()
            tmp_work = root / "tmpwork"
            tmp_work.mkdir(mode=0o700)
            docker_log = root / "docker.log"
            (bin_dir / "docker").write_text(
                f"""#!/usr/bin/env python3
import json, pathlib, sys
args = sys.argv[1:]
pathlib.Path({str(docker_log)!r}).open("a").write(" ".join(args) + "\\n")
if "--host" in args:
    i = args.index("--host")
    args = args[:i] + args[i+2:]
if args[:1] == ["context"]:
    print(json.dumps([{{"Name": "default", "Endpoints": {{"docker": {{"Host": "unix:///var/run/docker.sock"}}}}}}]))
elif args[:1] == ["info"]:
    print(json.dumps({{"ID": "d1", "ServerAPIVersion": "1.47", "SecurityOptions": ["name=seccomp"], "OSType": "linux", "OperatingSystem": "OrbStack", "MemTotal": 10**11}}))
elif args[:1] == ["version"]:
    print("27.0.0")
elif args[:2] == ["compose", "version"]:
    print("2.24.4")
elif "--profile" in args and "upgrade" in args and "config" in args:
    print(json.dumps({{"services": {_UPGRADE_JOBS!r}}}))
elif "compose" in args and "config" in args:
    print(json.dumps({{"services": {{"probe": {{"pull_policy": "never"}}, "mega2": {{"image": "genedna/mega2:latest"}}}}}}))
elif "compose" in args and "--help" in args:
    print("--pull string always missing never --policy --no-deps --no-start")
else:
    print("ok")
""",
                encoding="utf-8",
            )
            (bin_dir / "docker").chmod(0o755)
            for tool in ("ss", "lsof", "ifconfig"):
                tpath = bin_dir / tool
                tpath.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                tpath.chmod(0o755)
            (bin_dir / "orbctl").write_text("#!/bin/sh\nif [ \"$1\" = \"status\" ]; then echo Running; else echo 'MemAvailable: 10485760 kB'; fi\n", encoding="utf-8")
            (bin_dir / "orbctl").chmod(0o755)
            for sys_tool in ("awk", "basename", "bash", "cat", "chmod", "cp", "curl", "date", "dirname", "env", "grep", "head", "id", "mkdir", "mktemp", "mv", "openssl", "printf", "rm", "sed", "sh", "sleep", "sort", "stat", "tail", "touch", "tr", "uname", "uniq", "vm_stat", "wc"):
                found = shutil.which(sys_tool)
                if found and not (bin_dir / sys_tool).exists():
                    (bin_dir / sys_tool).symlink_to(found)
            (bin_dir / "python3").symlink_to(shutil.which("python3"))
            overrides = json.dumps([
                {"path": str(rust), "dev": 1, "free": 2147483648},
                {"path": str(pg), "dev": 2, "free": 0},
                {"path": str(state_dir), "dev": 3, "free": 2147483648},
            ])
            script = f"""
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
HOST_OS="linux"
MODE="storage"
ACCESS="local"
PORT_MEGA2="9000"
VOLUME_ACTION="keep"
VOL_DIR_RUSTFS="{rust}"
VOL_DIR_POSTGRES="{pg}"
VOL_DIR_REDIS=""
VOL_DIR_MEGA2=""
ENGINE_SNAPSHOT='{{"endpoint":"unix:///var/run/docker.sock","DaemonID":"d1","ServerAPIVersion":"1.47","mode":"rootful"}}'
ENGINE_ENDPOINT="unix:///var/run/docker.sock"
tui_keep_log() {{ :; }}
tui_stepper() {{ :; }}
tui_task_start() {{ :; }}
tui_task_end() {{ :; }}
tui_run() {{ "$@"; }}
ui_warn() {{ echo "UI_WARN:$2" >&2; }}
die() {{ echo "DIED:$1" >&2; exit 2; }}
make_py_runtime
dl29_resolve_tls() {{ return 0; }}
eval "$(declare -f dl29_run_tls_gateway | sed '1s/^dl29_run_tls_gateway/_orig_dl29_run_tls_gateway/')"
dl29_run_tls_gateway() {{
  if [[ "${{1:-}}" == "prune-releases" ]]; then
    return 0
  fi
  _orig_dl29_run_tls_gateway "$@"
}}
dl06_validate_scope_evidence() {{ return 0; }}
# Simulated engine without a manifest or authority container.
dl15_precheck_write() {{ return 0; }}
dl15_run_guarded() {{ shift; "$@"; }}
dl15_authority_override_path() {{ return 1; }}
apply_stack
"""
            env = dict(os.environ, PATH=str(bin_dir), TMPDIR=str(tmp_work), MEGA2_DEPLOY_LANG="en",
                       DL_WORKING_BYTES="10", DL_GENERATION_BYTES=str(10**15),
                       DL59_TEST_FS="1", DL59_TEST_FS_OVERRIDES=overrides)
            proc = subprocess.run([shutil.which("bash") or "/bin/bash", "-c", script], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertIn("RESOURCE_EXHAUSTED", proc.stderr)
            self.assertFalse((gw_dir / "install.lock").exists())
            log = docker_log.read_text(encoding="utf-8") if docker_log.exists() else ""
            self.assertNotIn("down -v", log)
            self.assertNotIn(" up -d", log)
            self.assertNotIn("shutdown", log.lower())

    def test_dl59_check_host_warnings_before_listener_abort(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            tmp_work = root / "tmpwork"
            tmp_work.mkdir(mode=0o700)
            docker = bin_dir / "docker"
            docker.write_text("#!/bin/sh\nif [ \"$1\" = \"compose\" ]; then echo 2.24.4; exit 0; fi\necho ok\n", encoding="utf-8")
            docker.chmod(0o755)
            (bin_dir / "python3").symlink_to(shutil.which("python3"))
            for sys_tool in ("awk", "basename", "bash", "cat", "chmod", "cp", "curl", "date", "dirname", "env", "grep", "head", "id", "mkdir", "mktemp", "mv", "openssl", "printf", "rm", "sed", "sh", "sleep", "sort", "stat", "tail", "touch", "tr", "uname", "uniq", "wc"):
                found = shutil.which(sys_tool)
                if found and not (bin_dir / sys_tool).exists():
                    (bin_dir / sys_tool).symlink_to(found)
            script = f"""
set -euo pipefail
source "{ROOT / 'deploy-local.sh'}"
TMP_DIR="{tmp_work}"
TUI_LOG="{tmp_work}/tui.log"
: > "$TUI_LOG"
ACCESS=external
HOST_OS=linux
uname() {{ echo Linux; }}
ui_warn() {{ echo "UI_WARN:$2"; }}
die() {{ echo "DIED:$1"; exit 2; }}
tui_task_start() {{ :; }}
tui_task_end() {{ :; }}
check_host
"""
            env = dict(os.environ, PATH=str(bin_dir), TMPDIR=str(tmp_work), MEGA2_DEPLOY_LANG="en", MEGA2_DEPLOY_HOST_OS="Linux")
            proc = subprocess.run([shutil.which("bash") or "/bin/bash", "-c", script], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
            text = proc.stdout + proc.stderr
            self.assertEqual(proc.returncode, 2, text)
            self.assertIn("UI_WARN:diagnostics degraded: ss", text)
            self.assertIn("UI_WARN:diagnostics degraded: lsof", text)
            self.assertIn("UI_WARN:diagnostics degraded: ip", text)
            self.assertLess(text.find("UI_WARN:diagnostics degraded: ss"), text.find("DIED:"))
            self.assertIn("lsof", text[text.find("DIED:"):])

    def test_dl59_local_pull_fallback_matrix(self):
        cases = (
            {"up": False, "run": True, "policy": "always"},
            {"up": False, "run": False, "policy": "never"},
            {"up": True, "run": False, "policy": "never"},
        )
        for case in cases:
            with self.subTest(case=case):
                self._assert_local_pull_case(**case)

    def _assert_local_pull_case(self, up, run, policy):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            state_dir = root / "state"
            state_dir.mkdir()
            gw_dir = state_dir / "secrets" / "proj"
            gw_dir.mkdir(parents=True, mode=0o700)
            (gw_dir / "tls").mkdir()
            tmp_work = root / "tmpwork"
            tmp_work.mkdir(mode=0o700)
            docker_log = root / "docker.log"
            rust = root / "rustfs"
            rust.mkdir()
            up_help = "--pull string always missing never" if up else ""
            run_help = "--pull string always missing never" if run else ""
            (bin_dir / "docker").write_text(
                f"""#!/usr/bin/env python3
import json, pathlib, sys
args = sys.argv[1:]
pathlib.Path({str(docker_log)!r}).open("a").write(" ".join(args) + "\\n")
raw = list(args)
if "--host" in args:
    i = args.index("--host")
    args = args[:i] + args[i+2:]
files = []
if "-f" in raw:
    idx = 0
    while idx < len(raw):
        if raw[idx] == "-f" and idx + 1 < len(raw):
            files.append(raw[idx+1])
        idx += 1
if args[:1] == ["context"]:
    print(json.dumps([{{"Name":"default","Endpoints":{{"docker":{{"Host":"unix:///var/run/docker.sock"}}}}}}]))
elif "info" in args:
    print(json.dumps({{"ID":"d1","ServerAPIVersion":"1.47","SecurityOptions":["name=seccomp"],"OSType":"linux","OperatingSystem":"OrbStack","MemTotal":10**11}}))
elif args[:1] == ["version"]:
    print("27.0.0")
elif "compose" in args and "version" in args:
    print("2.24.4")
elif "compose" in args and "config" in args:
    services = {{"nginx": {{"pull_policy": "always"}}, "redis": {{"pull_policy": "always"}}, "mega2": {{"pull_policy": "always"}}, "probe": {{"pull_policy": "never"}}}}
    for path in files:
        if path.endswith("dl59-pull-never.yml") and pathlib.Path(path).is_file():
            text = pathlib.Path(path).read_text()
            for name in ("nginx", "redis", "mega2"):
                if name in text:
                    services[name]["pull_policy"] = "never"
    print(json.dumps({{"services": services}}))
elif "compose" in args and "--help" in args:
    if "up" in args:
        print({up_help!r} + " --no-deps --no-start")
    elif "run" in args:
        print({run_help!r} + " --no-deps --no-start")
    else:
        print("--policy --no-deps --no-start")
elif "image" in args and "inspect" in args:
    print("[]")
else:
    print("ok")
""",
                encoding="utf-8",
            )
            (bin_dir / "docker").chmod(0o755)
            for sys_tool in ("awk", "basename", "bash", "cat", "chmod", "cp", "curl", "date", "dirname", "env", "grep", "head", "id", "mkdir", "mktemp", "mv", "openssl", "printf", "rm", "sed", "sh", "sleep", "sort", "stat", "tail", "touch", "tr", "uname", "uniq", "wc"):
                found = shutil.which(sys_tool)
                if found and not (bin_dir / sys_tool).exists():
                    (bin_dir / sys_tool).symlink_to(found)
            (bin_dir / "python3").symlink_to(shutil.which("python3"))
            script = f"""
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
HOST_OS="linux"
MODE="storage"
ACCESS="external"
BIND_IP="127.0.0.1"
DOMAIN=""
GW_WEB=8443
GW_GIT=9443
GW_S3=10443
SSH_ENABLED=false
VOLUME_ACTION="keep"
VOL_DIR_RUSTFS="{rust}"
DEPLOY_PULL_POLICY="{policy}"
ENGINE_SNAPSHOT='{{"endpoint":"unix:///var/run/docker.sock","DaemonID":"d1","ServerAPIVersion":"1.47","mode":"rootful"}}'
ENGINE_ENDPOINT="unix:///var/run/docker.sock"
DL29_TLS_MODE=custom
DL29_TLS_CA_FILE=""
tui_task_start() {{ :; }}
tui_task_end() {{ :; }}
tui_run() {{ "$@"; }}
die() {{ echo "DIED:$1" >&2; exit 2; }}
ui_warn() {{ :; }}
curl() {{ exit 0; }}
make_py_runtime
dl_compose_caps() {{ printf '%s\n' '{{"version":"2.24.4","override":true,"pull_policy":"never","up":{{"pull":true}},"run":{{"pull":true}}}}'; }}
dl_resources() {{ printf '%s\n' '{{"warnings":[],"ram_bytes":1,"disk_bytes":1,"compose":{{"up":{{"pull":true}},"run":{{"pull":true}}}}}}'; }}
_dl_apply_compose_and_budget
COMPOSE_UP_PULL={"1" if up else "0"}
COMPOSE_RUN_PULL={"1" if run else "0"}
DL10_OWNERSHIP_PROBED=1
prepare_host_volume_dirs
# Simulate configured readiness, retaining the actual pinned argv builder.
dl15_authority_override_path() {{ echo "$GATEWAY_DIR/auth.yml"; }}
touch "$GATEWAY_DIR/auth.yml"
printf 'services:\n  nginx:\n    pull_policy: never\n' > "$GATEWAY_DIR/pinned-images-override.yml"
dl15_run_guarded() {{
  local root="$GATEWAY_DIR" pid=$$
  shift 3
  _dl15_start_pinned tui_run "$@"
}}
start_gateway
"""
            env = dict(os.environ, PATH=str(bin_dir), TMPDIR=str(tmp_work), MEGA2_DEPLOY_LANG="en",
                       DL_WORKING_BYTES="10", DL_GENERATION_BYTES="30", MEGA2_DEPLOY_HOST_OS="Linux")
            proc = subprocess.run([shutil.which("bash") or "/bin/bash", "-c", script], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
            log = docker_log.read_text(encoding="utf-8") if docker_log.exists() else ""
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr + "\n" + log)
            lines = log.splitlines()
            redis_lines = [ln for ln in lines if " chown " in ln and " redis " in ln]
            nginx_run = [ln for ln in lines if " nginx -t" in ln or ln.rstrip().endswith(" nginx -t")]
            nginx_up = [ln for ln in lines if " up " in ln and ln.rstrip().endswith(" nginx")]
            self.assertFalse(redis_lines, log)
            self.assertTrue(nginx_run, log)
            self.assertTrue(nginx_up, log)
            self.assertIn("pinned-images-override.yml", nginx_run[-1])
            if run:
                self.assertIn("--pull never", nginx_run[-1])
            else:
                self.assertNotIn("--pull", nginx_run[-1])
            if not up:
                self.assertNotIn("--pull", nginx_up[-1])
                self.assertIn("dl59-pull-never.yml", nginx_up[-1])
            else:
                self.assertIn("--pull never", nginx_up[-1])
                self.assertNotIn("dl59-pull-never.yml", nginx_up[-1])

    def test_dl59_never_skips_registry_pull_probe(self):
        calls = []

        def run(args, **kwargs):
            calls.append(list(args))
            if "version" in args:
                return "2.24.4"
            if "config" in args:
                return json.dumps({"services": {"probe": {"pull_policy": "never"}}})
            return "--pull string always missing never --policy --no-deps --no-start --dry-run"

        caps = p.compose_caps(run, pull_policy="never")
        self.assertFalse(caps["pull_override"])
        self.assertFalse(any("--dry-run" in call for call in calls))

        def timeout_run(args, **kwargs):
            if "--dry-run" in args:
                raise p.Refusal("PLATFORM_PREFLIGHT", "probe unavailable or timed out: docker")
            return run(args, **kwargs)

        timed = p.compose_caps(timeout_run, pull_policy="always")
        self.assertFalse(timed["pull_override"])
        self.assertTrue(timed["override"])

        def pulling_before_eof(args, **kwargs):
            if "--dry-run" in args:
                raise p.Refusal(
                    "PLATFORM_PREFLIGHT",
                    "probe failed: docker:  ⠋ Image busybox:1.36 Pulling\nGet https://auth.docker.io/token: EOF",
                )
            return run(args, **kwargs)

        eof_proven = p.compose_caps(pulling_before_eof, pull_policy="always")
        self.assertTrue(eof_proven["pull_override"])

        def pulling_before_timeout(args, **kwargs):
            if "--dry-run" in args:
                cause = subprocess.TimeoutExpired(args, 8.0, stderr=b" \xe2\xa0\x8b Image busybox:1.36 Pulling\n")
                raise p.Refusal("PLATFORM_PREFLIGHT", "probe unavailable or timed out: docker") from cause
            return run(args, **kwargs)

        timeout_proven = p.compose_caps(pulling_before_timeout, pull_policy="always")
        self.assertTrue(timeout_proven["pull_override"])

    def test_dl59_rerun_restores_operator_tag_and_keeps_typed_digest(self):
        dig = "sha256:" + "a" * 64
        typed = "sha256:" + "c" * 64

        def choices(image, label):
            with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
                path = Path(tmp) / "deploy-local.compose.yml"
                path.write_text(json.dumps({"services": {"mega2": {
                    "image": image,
                    "labels": {"ai.gitmega.deploy-local.operator-image": label},
                    "environment": {},
                }}}), encoding="utf-8")
                buf = io.BytesIO()
                wrapper = io.TextIOWrapper(buf, encoding="utf-8")
                with patch.object(sys, "stdout", wrapper):
                    app.load_choices(str(path), "storage")
                    wrapper.flush()
                parts = buf.getvalue().split(b"\0")[:-1]
                return {parts[i].decode(): parts[i + 1].decode() for i in range(0, len(parts), 2)}

        restored = choices("genedna/mega2:latest@" + dig, "genedna/mega2:latest")
        self.assertEqual(restored["IMAGE_MEGA2"], "genedna/mega2:latest")
        kept = choices("genedna/mega2@" + typed, "genedna/mega2@" + typed)
        self.assertEqual(kept["IMAGE_MEGA2"], "genedna/mega2@" + typed)

    def test_dl59_traces_rerender_reapplies_approved_images(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            root = Path(tmp)
            final = root / "final.json"
            dig = "sha256:" + "a" * 64
            pinned = "genedna/mega2:latest@" + dig
            final.write_text(json.dumps({"services": {"mega2": {"image": pinned, "labels": {
                "ai.gitmega.deploy-local.operator-image": "genedna/mega2:latest"
            }}}}), encoding="utf-8")
            (root / "final.json.dl59-images.json").write_text(json.dumps({
                "mega2": {"image": pinned, "operator": "genedna/mega2:latest"}
            }), encoding="utf-8")
            final.write_text(json.dumps({"services": {"mega2": {"image": "genedna/mega2:latest"}}}), encoding="utf-8")
            script = f"""
set -euo pipefail
source "{ROOT / 'deploy-local.sh'}"
TMP_DIR="{root}"
make_py_runtime
_dl_reapply_approved_images "{final}"
"""
            proc = subprocess.run([shutil.which("bash") or "/bin/bash", "-c", script], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            published = json.loads(final.read_text(encoding="utf-8"))
            self.assertEqual(published["services"]["mega2"]["image"], pinned)
            self.assertEqual(published["services"]["mega2"]["labels"]["ai.gitmega.deploy-local.operator-image"], "genedna/mega2:latest")
            final.write_text(json.dumps({"services": {"mega2": {"image": "genedna/mega2:latest"}, "redis": {"image": "redis:7"}}}), encoding="utf-8")
            bad = subprocess.run([shutil.which("bash") or "/bin/bash", "-c", script], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
            self.assertNotEqual(bad.returncode, 0, bad.stdout + bad.stderr)

    def test_dl59_unprobed_rustfs_never_runs_legacy_chown(self):
        with tempfile.TemporaryDirectory() as tmp:
            leaf = Path(tmp) / "rustfs"
            leaf.mkdir()
            before = leaf.stat()
            script = """
set -eu
source ./deploy-local.sh
HOST_OS=linux
VOL_DIR_RUSTFS="$1"
DL10_OWNERSHIP_PROBED=0
die() { echo "$1"; exit 2; }
chown() { exit 88; }
tui_run() { exit 89; }
prepare_host_volume_dirs
"""
            for policy in ("always", "never"):
                proc = subprocess.run(["bash", "-c", script, "_", str(leaf)], cwd=ROOT,
                                      env=dict(os.environ, DEPLOY_PULL_POLICY=policy, MEGA2_DEPLOY_LANG="en"),
                                      capture_output=True, text=True, timeout=60)
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertIn("write probe required", proc.stdout)
                self.assertEqual((leaf.stat().st_uid, leaf.stat().st_gid), (before.st_uid, before.st_gid))

    def test_dl87_wizard_configured_hold_and_ref_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            auth = root / "secrets/alpha"
            auth.mkdir(parents=True)
            docker = root / "docker"
            docker.write_text("""#!/usr/bin/env python3
import json, os, pathlib, sys
root = pathlib.Path(os.environ["DEPLOY_DIR"])
args = sys.argv[1:]
with (root / "calls").open("a") as out:
    print(json.dumps(args), file=out)
if "config" in args:
    print((root / "model").read_text())
elif "inspect" in args:
    print(json.dumps([{"Id":"sha256:" + "a"*64}]))
elif "up" in args or "run" in args:
    assert (root / "holding").exists()
else:
    sys.exit(5)
""")
            docker.chmod(0o755)
            # Stand-in for the sibling configured hold CLI. Use the real
            # manifest comparison and canonical override writer.
            (root / "hold.py").write_text("""import json, os, sys
from pathlib import Path
sys.path.insert(0, os.environ["SCRIPTS"])
from deploy_local.py import manifest as m
args = sys.argv[1:]
def opt(key):
    return args[args.index(key)+1]
root = Path(opt("--deploy-dir"))
auth = Path(opt("--authority-root"))
assert args[0] == "hold-session" and opt("--op") == "deploy"
assert os.environ["DOCKER_HOST"] == "unix:///fixture"
assert opt("--pull") == "always" and opt("--project") == "alpha"
assert [args[i+1] for i, a in enumerate(args) if a == "--compose-file"] == ["base file", "extra", "gateway", "web", "bootstrap", "labels"]
refs = json.loads(opt("--config-refs"))
assert refs == {"mega2": os.environ["REF"]}
ready = Path(opt("--ready"))
try:
    doc = m.preflight_existing_pin_refs(auth, "alpha", refs, m.DockerClient())
except m.AuthorityError as exc:
    ready.write_text(json.dumps(exc.as_dict()))
    sys.exit(3)
if not doc:
    doc = m.new_manifest("dep", "alpha", auth)
    doc["pinned_images"] = {"mega2": {"image_ref": refs["mega2"], "image_id": "a"*64, "digest": "b"*64}}
    m.sync_manifest_durable(m.manifest_path(auth), doc)
    (root / "pull").touch()
m.write_pinned_override(auth, "alpha", refs)
(root / "holding").touch()
ready.write_text("ok")
Path(opt("--release-fifo")).read_text()
(root / "holding").unlink()
""")
            script = """
set -euo pipefail
source ./deploy-local.sh
PROJECT=alpha
ENGINE_ENDPOINT=unix:///fixture
COMPOSE_DIR="$DEPLOY_DIR"
COMPOSE_FILE="base file"
EXTRA_COMPOSE_FILE=extra
ACTIVE_GATEWAY=gateway
DLWB_OVERRIDE_FILE=web
EXTRA_BOOTSTRAP_COMPOSE=bootstrap
DL06_LABELS_FILE=labels
DEPLOY_PULL_POLICY=always
dl15_manifest_py() { echo "$DEPLOY_DIR/hold.py"; }
dl15_authority_override_path() { echo "$DEPLOY_DIR/auth.yml"; }
touch "$DEPLOY_DIR/auth.yml"
tui_run docker_compose up -d --pull missing --pull=always --wait mega2
"""
            def start(ref, supported="1", command=script):
                (root / "model").write_text(json.dumps({"services": {"mega2": {"image": ref}}}))
                (root / "calls").write_text("")
                env = dict(os.environ, DEPLOY_DIR=str(root), SCRIPTS=str(ROOT / "scripts"), REF=ref,
                           PATH=str(root) + os.pathsep + os.environ["PATH"], COMPOSE_UP_PULL=supported)
                proc = subprocess.run(["bash", "-c", command], cwd=ROOT, env=env,
                                      capture_output=True, text=True, timeout=90)
                self.assertFalse((root / "holding").exists())
                return proc, [json.loads(row) for row in (root / "calls").read_text().splitlines()]

            for supported in ("1", "0"):
                proc, calls = start("example/mega2:one", supported)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr + repr(calls))
                up, = [args for args in calls if "up" in args]
                self.assertEqual([up[i+1] for i, arg in enumerate(up) if arg == "-f"],
                                 ["base file", "extra", "gateway", "web", "bootstrap", "labels",
                                  str(root / "auth.yml"), str(auth / "pinned-images-override.yml")])
                flags = ["--pull", "never"] if supported == "1" else []
                tail_args = up[up.index("up"):]
                if supported == "1":
                    self.assertEqual(sorted(tail_args), sorted(["up", *flags, "-d", "--wait", "mega2"]), tail_args)
                    self.assertEqual(tail_args.count("--pull"), 1, tail_args)
                    self.assertEqual(tail_args[tail_args.index("--pull") + 1], "never", tail_args)
                else:
                    self.assertEqual(tail_args, ["up", "-d", "--wait", "mega2"])
                self.assertIn("never", (auth / "pinned-images-override.yml").read_text())
                if supported == "1":
                    (root / "pull").unlink()
            for command in (script, script.split("tui_run docker_compose")[0] + '_dl15_preflight_refs "$DEPLOY_DIR/model"'):
                proc, calls = start("example/mega2:changed", command=command)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("IMAGE_DRIFT_BLOCKED", proc.stderr)
                self.assertFalse((root / "pull").exists())
                self.assertFalse(any("up" in args or "pull" in args for args in calls))

            manifest_path = auth / "deployment-manifest.json"
            doc = json.loads(manifest_path.read_text())
            resolved = "example/mega2:one@sha256:" + "b" * 64
            doc["pinned_images"]["mega2"]["image_ref"] = resolved
            manifest_path.write_text(json.dumps(doc))
            proc, calls = start("example/mega2:one", command=script.split("tui_run docker_compose")[0]
                                + '_dl15_preflight_refs "$DEPLOY_DIR/model"')
            self.assertEqual(proc.returncode, 0, proc.stderr)
            service = json.loads((root / "model").read_text())["services"]["mega2"]
            self.assertEqual(service["image"], resolved)
            self.assertEqual(service["labels"]["ai.gitmega.deploy-local.operator-image"], "example/mega2:one")

    def test_dl59_cedar_restart_forces_pull_never_with_up_pull(self):
        script = """
set -euo pipefail
source ./deploy-local.sh
COMPOSE_UP_PULL=1
DEPLOY_PULL_POLICY=always
PORT_MEGA2=9000
dl_assert_engine_pin() { :; }
tui_task_start() { :; }
tui_task_end() { :; }
check_health() { :; }
tui_run() { "$@"; }
docker_compose() { printf '%s\n' "$@"; }
_dl_restart_mega2_with_cedar
"""
        run = subprocess.run(["bash", "-c", script], cwd=ROOT, capture_output=True, text=True, timeout=30)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.splitlines(),
                         ["up", "-d", "--no-deps", "--wait", "--force-recreate", "--pull", "never", "mega2"])

    def test_dl59_cedar_restart_uses_pull_never_fallback(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            tmp_work = root / "tmpwork"
            tmp_work.mkdir(mode=0o700)
            docker_log = root / "docker.log"
            (bin_dir / "docker").write_text(
                f"""#!/usr/bin/env python3
import json, pathlib, sys
args = sys.argv[1:]
pathlib.Path({str(docker_log)!r}).open("a").write(" ".join(args) + "\\n")
raw = list(args)
if "--host" in args:
    i = args.index("--host")
    args = args[:i] + args[i+2:]
files = []
idx = 0
while idx < len(raw):
    if raw[idx] == "-f" and idx + 1 < len(raw):
        files.append(raw[idx+1])
    idx += 1
if "compose" in args and "config" in args:
    policy = "always"
    for path in files:
        if path.endswith("dl59-pull-never.yml") and pathlib.Path(path).is_file() and "mega2" in pathlib.Path(path).read_text():
            policy = "never"
    print(json.dumps({{"services": {{"mega2": {{"pull_policy": policy}}}}}}))
else:
    print("ok")
""",
                encoding="utf-8",
            )
            (bin_dir / "docker").chmod(0o755)
            for sys_tool in ("awk", "basename", "bash", "cat", "chmod", "cp", "dirname", "env", "grep", "id", "mkdir", "mktemp", "python3", "rm", "sed", "sh", "stat", "uname"):
                found = shutil.which(sys_tool)
                if found and not (bin_dir / sys_tool).exists():
                    (bin_dir / sys_tool).symlink_to(found)
            script = f"""
set -euo pipefail
source "{ROOT / 'deploy-local.sh'}"
TMP_DIR="{tmp_work}"
TUI_LOG="{tmp_work}/tui.log"
: > "$TUI_LOG"
COMPOSE_FILE="{ROOT / 'linux-storage-only-compose.yml'}"
COMPOSE_DIR="{ROOT}"
PROJECT="proj"
PORT_MEGA2="9000"
COMPOSE_UP_PULL=0
DEPLOY_PULL_POLICY="never"
EXTRA_BOOTSTRAP_COMPOSE="{tmp_work}/bootstrap-cedar.yml"
ENGINE_SNAPSHOT=""
tui_task_start() {{ :; }}
tui_task_end() {{ :; }}
tui_run() {{ "$@"; }}
tui_logs_hint() {{ :; }}
check_health() {{ :; }}
die() {{ echo "DIED:$1" >&2; exit 2; }}
make_py_runtime
_dl_restart_mega2_with_cedar
"""
            env = dict(os.environ, PATH=str(bin_dir), TMPDIR=str(tmp_work), MEGA2_DEPLOY_LANG="en")
            proc = subprocess.run([shutil.which("bash") or "/bin/bash", "-c", script], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
            log = docker_log.read_text(encoding="utf-8") if docker_log.exists() else ""
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr + "\n" + log)
            cedar = [ln for ln in log.splitlines() if " up " in ln and ln.rstrip().endswith(" mega2")]
            self.assertTrue(cedar, log)
            self.assertIn("dl59-pull-never.yml", cedar[-1])
            self.assertNotIn("--pull", cedar[-1])

