"""Exercise the deployment wizard with a real terminal and Compose renderer, without starting containers."""
import errno
import json
import os
from pathlib import Path
import pty
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
PLATFORM = "macos-orbstack" if sys.platform == "darwin" else "linux"
SH00 = ROOT / "scripts" / "deploy_local" / "sh_00_base.sh"
RUNNER = """
source "$WIZARD_ROOT/deploy-local.sh"
eval "$(declare -f run_py | sed '1s/^run_py/dl_real_run_py/')"
check_host() { HOST_OS=$WIZARD_OS; }
download_compose_file() { cp "$WIZARD_ROOT/${1##*/}" "$2"; }
load_our_runtime() { OUR_PIDS=" "; OUR_PORTS=" "; }
collect_listeners() { LISTENER_INFO=""; }
run_py() {
  if [[ "$1" == interface-ips ]]; then echo 192.0.2.9
  else dl_real_run_py "$@"; fi
}
docker() {
  case "$1 $2" in
    'ps -aq') if [[ "$WIZARD_EXISTING" == 1 ]]; then echo container; fi ;;
    'volume ls') if [[ "$WIZARD_EXISTING" == 1 && "${WIZARD_NAMED_VOLUMES:-1}" == 1 ]]; then echo test-volume; fi ;;
    'volume inspect') return 1 ;;
    *) echo "Unexpected Docker operation: $*" >&2; return 1 ;;
  esac
}
apply_stack() {
  reset_builder_env
  run_builder "$TMP_DIR/config.json" "$TMP_DIR/test-override.yml" >/dev/null || return 1
  EXTRA_COMPOSE_FILE="$TMP_DIR/test-override.yml"
  docker_compose config --format json | run_python_code 'import json,sys
cfg=json.load(sys.stdin)
mega2=cfg["services"]["mega2"]
env=mega2["environment"]
print("OCI=" + env["MEGA_OCI__ENABLED"], "ARTIFACTS=" + env["MEGA_ARTIFACTS__ENABLED"],
      "OCI_MAX=" + str(env.get("MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES", "")))
vols={s: [{"type": v["type"], "source": v.get("source"), "target": v["target"]} for v in (cfg["services"][s].get("volumes") or [])] for s in ("rustfs", "postgres", "redis", "mega2")}
print("APPLY_VOLUMES=" + json.dumps(vols, sort_keys=True))
print("APPLY_SSH=" + ":".join([
  sys.argv[1],
  sys.argv[2],
  sys.argv[3],
  ",".join(str(x) for x in (mega2.get("command") or [])),
  str(env.get("MEGA_GIT__SSH_RECEIVE_PACK", "")),
]))' "${SSH_ENABLED:-}" "${PORT_SSH:-}" "${GW_SSH:-}"
  printf 'APPLY_TEST_ACCOUNT=%s:%s:%s:%s:%s:%s\\n' \
    "${TEST_ACCOUNT_ENABLED:-}" "${FEISHU_ENABLED:-}" "${TEST_USER:-}" "${TEST_EMAIL:-}" \
    "$([[ -n "${TEST_PASSWORD:-}" ]] && echo 1 || echo 0)" \
    "$([[ -n "${TEST_SSH_PUBKEY:-}" ]] && echo 1 || echo 0)"
  printf 'APPLY %s %s %s %s %s %s %s %s\\n' "$MODE" "$ACCESS" "$VOLUME_ACTION" "$IMAGE_MEGA2" "$DEPLOY_PULL_POLICY" "${GW_GIT:-}" "$DOMAIN" "$GATEWAY_IMAGE"
}
main "$@"
"""


def run_terminal(work, arg, keys, existing=False, term="dumb", pipe=False, language="zh", preset=False, extra_env=None):
    tmp_dir = work / "tmp"
    tmp_dir.mkdir(mode=0o700, exist_ok=True)
    tmp_dir.chmod(0o700)
    pid, fd = pty.fork()
    if pid == 0:
        env = dict(os.environ, TERM=term, NO_COLOR="1", WIZARD_ROOT=str(ROOT),
                   WIZARD_OS="macos" if sys.platform == "darwin" else "linux",
                   WIZARD_EXISTING=str(int(existing)), MEGA2_DEPLOY_DIR=str(work / "state"),
                   MEGA2_DEPLOY_PULL_POLICY="always", TMPDIR=str(tmp_dir))
        if extra_env:
            env.update(extra_env)
        env["MEGA2_DEPLOY_LANG"] = language if preset else ""
        if pipe:  # curl | bash leaves stdin occupied. The wizard must read /dev/tty.
            os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
        os.execlpe("bash", "bash", "-c", RUNNER, "test", *([str(arg)] if arg else []), env)
    data = bytearray()
    pos = 0
    exited = False
    try:
        selection = [] if preset else [("选择语言 / Select language", "2\n" if language == "en" else "\n")]
        for prompt, key in [*selection, *keys, (None, None)]:
            expected = prompt.encode() if prompt else None
            # Compose rendering and bundled Python startup share the CI host.
            deadline = time.monotonic() + 60
            while expected is None or data.find(expected, pos) < 0:
                if time.monotonic() >= deadline:
                    raise AssertionError(f"Timed out at {prompt!r}\n{data.decode(errors='replace')}")
                if not select.select([fd], [], [], 0.2)[0]:
                    continue
                try:
                    chunk = os.read(fd, 8192)
                except OSError as err:
                    if err.errno != errno.EIO:
                        raise
                    chunk = b""
                if not chunk:
                    if expected:
                        raise AssertionError(f"Missed {prompt!r}\n{data.decode(errors='replace')}")
                    break
                data.extend(chunk)
            if expected:
                pos = data.index(expected, pos) + len(expected)
                os.write(fd, key.encode())
        _, status = os.waitpid(pid, 0)
        exited = True
        output = data.decode().replace("\r", "")
        if os.waitstatus_to_exitcode(status) != 0:
            raise AssertionError(output)
        if not (extra_env and "TMPDIR" in extra_env):
            leftovers = sorted(p.name for p in tmp_dir.iterdir() if p.name.startswith("deploy-local"))
            if leftovers:
                raise AssertionError(f"Leftover temporary runtime directories: {leftovers}")
        return output
    finally:
        if not exited:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        os.close(fd)


class InstallerGateTests(unittest.TestCase):
    def _write_docker_info_compose_stub(self, bin_dir: Path) -> None:
        docker = bin_dir / "docker"
        docker.write_text(
            "#!/bin/sh\n"
            "if [ \"$1\" = \"info\" ]; then\n"
            "  exit 0\n"
            "fi\n"
            "if [ \"$1\" = \"compose\" ] && [ \"$2\" = \"version\" ]; then\n"
            "  echo \"Docker Compose version v5.5.0\"\n"
            "  exit 0\n"
            "fi\n"
            "exit 1\n"
        )
        docker.chmod(0o755)

    def test_strict_engine_rejects_unavailable_docker(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_bin = Path(tmp) / "bin"
            fake_bin.mkdir()
            docker = fake_bin / "docker"
            docker.write_text("#!/bin/sh\nexit 1\n")
            docker.chmod(0o755)
            env = dict(os.environ, PATH=str(fake_bin) + os.pathsep + os.environ["PATH"],
                       MEGA2_DEPLOY_LANG="en", NO_COLOR="1", TERM="dumb")
            result = subprocess.run(
                [str(ROOT / "deploy-local.sh"), "--self-test", "--strict-engine"],
                cwd=ROOT, env=env, capture_output=True, text=True, timeout=180)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("Docker Compose is required by --strict-engine", result.stdout + result.stderr)

    def test_strict_engine_rejects_unreachable_daemon(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_bin = Path(tmp) / "bin"
            fake_bin.mkdir()
            docker = fake_bin / "docker"
            docker.write_text(
                "#!/bin/sh\n"
                "if [ \"$1\" = \"compose\" ] && [ \"$2\" = \"version\" ]; then\n"
                "  echo \"Docker Compose version v5.5.0\"\n"
                "  exit 0\n"
                "fi\n"
                "exit 1\n"
            )
            docker.chmod(0o755)
            env = dict(os.environ, PATH=str(fake_bin) + os.pathsep + os.environ["PATH"],
                       MEGA2_DEPLOY_LANG="en", NO_COLOR="1", TERM="dumb")
            result = subprocess.run(
                [str(ROOT / "deploy-local.sh"), "--self-test", "--strict-engine"],
                cwd=ROOT, env=env, capture_output=True, text=True, timeout=180)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("Docker Compose is required by --strict-engine", result.stdout + result.stderr)

    def test_strict_engine_rejects_missing_curl(self):
        with tempfile.TemporaryDirectory() as tmp:
            no_curl_bin = Path(tmp) / "bin"
            no_curl_bin.mkdir()
            for entry in os.environ.get("PATH", "").split(os.pathsep):
                if not entry:
                    continue
                d = Path(entry)
                if not d.is_dir():
                    continue
                for item in d.iterdir():
                    if item.name in {"curl", "docker"}:
                        continue
                    dst = no_curl_bin / item.name
                    if not dst.exists() and (item.is_file() or item.is_symlink()) and os.access(item, os.X_OK):
                        try:
                            dst.symlink_to(item)
                        except OSError:
                            pass
            self._write_docker_info_compose_stub(no_curl_bin)
            env = dict(os.environ, PATH=str(no_curl_bin), MEGA2_DEPLOY_LANG="en", NO_COLOR="1", TERM="dumb")
            result = subprocess.run(
                [str(ROOT / "deploy-local.sh"), "--self-test", "--strict-engine"],
                cwd=ROOT, env=env, capture_output=True, text=True, timeout=180)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("curl is required by --strict-engine", result.stdout + result.stderr)

    def test_strict_engine_rejects_missing_official_compose(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_bin = Path(tmp) / "bin"
            fake_bin.mkdir()
            self._write_docker_info_compose_stub(fake_bin)
            env = dict(os.environ, PATH=str(fake_bin) + os.pathsep + os.environ.get("PATH", ""),
                       MEGA2_DEPLOY_LANG="en", NO_COLOR="1", TERM="dumb")
            script_src = (ROOT / "deploy-local.sh").read_text(encoding="utf-8")
            result = subprocess.run(
                ["bash", "-s", "--", "--self-test", "--strict-engine"],
                input=script_src, cwd=tmp, env=env, capture_output=True, text=True, timeout=180)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("four official compose files are required by --strict-engine", result.stdout + result.stderr)

    def test_cwd_hijack_and_stdin_pipe_mktemp(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            hostile = work / "hostile"
            hostile.mkdir()
            for module in ("json", "socket", "urllib", "pathlib", "subprocess", "tempfile"):
                (hostile / (module + ".py")).write_text("raise SystemExit(99)\n")
            for compose in ROOT.glob("*-compose.yml"):
                (hostile / compose.name).symlink_to(compose)
            canary = hostile / "pwned"
            (hostile / "scripts" / "deploy_local").mkdir(parents=True)
            (hostile / "scripts" / "deploy_local" / "build.py").write_text(
                f"from pathlib import Path\nPath({str(canary)!r}).write_text('pwned')\nraise SystemExit(99)\n"
            )
            private_tmp = work / "private-tmp"
            private_tmp.mkdir(mode=0o700)
            private_tmp.chmod(0o700)
            fake_bin = work / "bin"
            fake_bin.mkdir()
            record = work / "created-directories"
            mktemp = fake_bin / "mktemp"
            mktemp.write_text("""#!/bin/bash
set -e
path=$("$REAL_MKTEMP" "$@")
case " $* " in
  *" -d "*)
    mode=$(stat -f '%Lp' "$path" 2>/dev/null) && [[ "$mode" =~ ^[0-7]+$ ]] || mode=$(stat -c '%a' "$path")
    owner=$(stat -f '%u' "$path" 2>/dev/null) && [[ "$owner" =~ ^[0-9]+$ ]] || owner=$(stat -c '%u' "$path")
    [[ "$mode" == 700 && "$owner" == "$(id -u)" && ! -L "$path" ]] || exit 91
    printf '%s\\n' "$path" >> "$MKTEMP_RECORD"
    ;;
esac
printf '%s\\n' "$path"
""")
            mktemp.chmod(0o755)
            env = dict(os.environ, PATH=str(fake_bin) + os.pathsep + os.environ["PATH"],
                       PYTHONPATH=str(hostile), TMPDIR=str(private_tmp),
                       REAL_MKTEMP=shutil.which("mktemp"), MKTEMP_RECORD=str(record),
                       MEGA2_DEPLOY_LANG="en", NO_COLOR="1", TERM="dumb")
            piped = (ROOT / "deploy-local.sh").read_text() + "\nprintf 'PIPE_OK\\n'\n"
            result = subprocess.run(["bash", "-s", "--", "--self-test"],
                                    cwd=hostile, env=env, input=piped, capture_output=True,
                                    text=True, timeout=300)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("PIPE_OK", result.stdout)
            self.assertFalse(canary.exists())
            created = [Path(line) for line in record.read_text().splitlines()]
            self.assertGreaterEqual(len(created), 2)
            for directory in created:
                self.assertFalse(directory.exists(), str(directory))
            self.assertEqual(list(work.rglob("__pycache__")), [])

    def test_run_py_no_dash_c_and_payload_over_131kb(self):
        script_text = (ROOT / "deploy-local.sh").read_text()
        self.assertNotIn("python3 -c", script_text)
        self.assertNotIn("python3 - ", script_text)
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, TMPDIR=tmp, MEGA2_DEPLOY_LANG="en", NO_COLOR="1", TERM="dumb")
            command = """source "$1/deploy-local.sh"
trap cleanup_tmp EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
make_tmp
padding=$(head -c 140000 /dev/zero | tr '\\000' x)
big_script="import sys
#$padding
print(1024 ** 3 if sys.argv[1] == '1G' else 0)
"
run_python_code "$big_script" 1G
"""
            result = subprocess.run(["bash", "-c", command, "test", str(ROOT)],
                                    cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(result.stdout.strip(), "1073741824")
            self.assertEqual(list(Path(tmp).rglob("__pycache__")), [])
            self.assertEqual(list(Path(tmp).iterdir()), [])

        with tempfile.TemporaryDirectory() as tmp2:
            work2 = Path(tmp2)
            priv2 = work2 / "priv"
            priv2.mkdir(mode=0o700)
            priv2.chmod(0o700)
            sandbox = work2 / "big-bundle"
            shutil.copytree(ROOT / "scripts" / "deploy_local", sandbox / "scripts" / "deploy_local")
            app_py = sandbox / "scripts" / "deploy_local" / "py" / "app.py"
            app_text = app_py.read_text(encoding="utf-8")
            pad_lines = "".join("#" + ("x" * 120) + "\n" for _ in range(500))
            app_py.write_text(app_text + pad_lines, encoding="utf-8")
            self.assertGreater(app_py.stat().st_size, 131072)
            r_b = subprocess.run(
                [sys.executable, "-I", "-B", str(sandbox / "scripts" / "deploy_local" / "build.py"), "--write"],
                cwd=sandbox, capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(r_b.returncode, 0, r_b.stdout + r_b.stderr)
            env2 = dict(os.environ, TMPDIR=str(priv2), MEGA2_DEPLOY_LANG="en", NO_COLOR="1", TERM="dumb")
            cmd2 = 'source "$1/deploy-local.sh"\ntrap cleanup_tmp EXIT\nmake_tmp\nrun_py normalize-size 1G\n'
            r_m = subprocess.run(["bash", "-c", cmd2, "test", str(sandbox)], cwd=sandbox, env=env2, capture_output=True, text=True, timeout=60)
            self.assertEqual(r_m.returncode, 0, r_m.stdout + r_m.stderr)
            self.assertEqual(r_m.stdout.strip(), "1073741824")
            self.assertEqual(list(priv2.rglob("__pycache__")), [])
            self.assertEqual(list(priv2.iterdir()), [])

    def test_signal_interrupts_remove_private_directories(self):
        for signal_name in ("INT", "TERM"):
            with self.subTest(signal=signal_name), tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp)
                private_tmp = work / "private-tmp"
                private_tmp.mkdir(mode=0o700)
                private_tmp.chmod(0o700)
                fake_bin = work / "bin"
                fake_bin.mkdir()
                record = work / "created-directories"
                mktemp = fake_bin / "mktemp"
                mktemp.write_text("""#!/bin/bash
set -e
path=$("$REAL_MKTEMP" "$@")
case " $* " in
  *" -d "*) printf '%s\\n' "$path" >> "$MKTEMP_RECORD" ;;
esac
printf '%s\\n' "$path"
""")
                mktemp.chmod(0o755)
                python = fake_bin / "python3"
                python.write_text("""#!/bin/bash
kill "-$INSTALLER_SIGNAL" "$INSTALLER_PID"
exit 143
""")
                python.chmod(0o755)
                env = dict(os.environ, PATH=str(fake_bin) + os.pathsep + os.environ["PATH"],
                           TMPDIR=str(private_tmp), REAL_MKTEMP=shutil.which("mktemp"),
                           MKTEMP_RECORD=str(record), INSTALLER_SIGNAL=signal_name,
                           MEGA2_DEPLOY_LANG="en", NO_COLOR="1", TERM="dumb")
                command = 'INSTALLER_PID=$$; export INSTALLER_PID; exec "$1/deploy-local.sh" --self-test'
                result = subprocess.run(
                    ["bash", "-c", command, "test", str(ROOT)],
                    cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
                )
                self.assertEqual(result.returncode, 130 if signal_name == "INT" else 143, result.stdout + result.stderr)
                created = [Path(line) for line in record.read_text().splitlines()]
                self.assertGreaterEqual(len(created), 2)
                for directory in created:
                    self.assertFalse(directory.exists(), str(directory))

    def test_private_runtime_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            unsafe = work / "unsafe-tmp"
            unsafe.mkdir()
            unsafe.chmod(0o770)
            env = dict(os.environ, TMPDIR=str(unsafe), MEGA2_DEPLOY_LANG="en", NO_COLOR="1", TERM="dumb")
            rejected = subprocess.run([str(ROOT / "deploy-local.sh"), "--self-test"],
                                      cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
            self.assertNotEqual(rejected.returncode, 0, rejected.stdout + rejected.stderr)
            self.assertIn("unsafe TMPDIR", rejected.stdout + rejected.stderr)

            target = work / "external-target"
            target.mkdir(mode=0o700)
            target.chmod(0o700)
            private_tmp = work / "private-tmp"
            private_tmp.mkdir(mode=0o700)
            private_tmp.chmod(0o700)
            command = """source "$1/deploy-local.sh"
trap cleanup_tmp EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
make_tmp
rm -rf "$SCRIPT_RUNTIME_DIR"
ln -s "$2" "$SCRIPT_RUNTIME_DIR"
run_py generate-password
"""
            env["TMPDIR"] = str(private_tmp)
            linked = subprocess.run(["bash", "-c", command, "test", str(ROOT), str(target)],
                                    cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
            self.assertNotEqual(linked.returncode, 0, linked.stdout + linked.stderr)
            self.assertIn("unsafe Python runtime directory", linked.stdout + linked.stderr)
            self.assertEqual(list(target.iterdir()), [])

    def test_inherited_runtime_env_ignored_and_caller_dir_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            priv_tmp = work / "priv-tmp"
            priv_tmp.mkdir(mode=0o700)
            priv_tmp.chmod(0o700)
            caller_rt = work / "caller-rt"
            caller_rt.mkdir(mode=0o700)
            caller_rt.chmod(0o700)
            rt_sentinel = caller_rt / "keep.txt"
            rt_sentinel.write_text("preserve-rt\n", encoding="utf-8")
            caller_tmp = work / "caller-tmp"
            caller_tmp.mkdir(mode=0o700)
            caller_tmp.chmod(0o700)
            tmp_sentinel = caller_tmp / "keep.txt"
            tmp_sentinel.write_text("preserve-tmp\n", encoding="utf-8")

            sleeper = subprocess.Popen([sys.executable, "-I", "-B", "-c", "import signal; signal.pause()"])
            try:
                base_env = dict(
                    os.environ,
                    TMPDIR=str(priv_tmp),
                    SCRIPT_RUNTIME_DIR=str(caller_rt),
                    TMP_DIR=str(caller_tmp),
                    TEST_SRV_PID=str(sleeper.pid),
                    DL_OWNED_RUNTIME_DIR=str(caller_rt),
                    DL_OWNED_TMP_DIR=str(caller_tmp),
                    MEGA2_DEPLOY_LANG="en",
                    NO_COLOR="1",
                    TERM="dumb",
                )
                r_ok = subprocess.run(
                    [str(ROOT / "deploy-local.sh"), "--self-test"],
                    cwd=ROOT, env=base_env, capture_output=True, text=True, timeout=180,
                )
                self.assertEqual(r_ok.returncode, 0, r_ok.stdout + r_ok.stderr)
                self.assertEqual(rt_sentinel.read_text(encoding="utf-8"), "preserve-rt\n")
                self.assertEqual(tmp_sentinel.read_text(encoding="utf-8"), "preserve-tmp\n")
                self.assertIsNone(sleeper.poll())
                self.assertEqual(list(priv_tmp.iterdir()), [])

                bad_env = dict(base_env, TMPDIR=str(work / "missing-tmpdir"))
                r_fail = subprocess.run(
                    [str(ROOT / "deploy-local.sh"), "--self-test"],
                    cwd=ROOT, env=bad_env, capture_output=True, text=True, timeout=60,
                )
                self.assertNotEqual(r_fail.returncode, 0)
                self.assertEqual(rt_sentinel.read_text(encoding="utf-8"), "preserve-rt\n")
                self.assertEqual(tmp_sentinel.read_text(encoding="utf-8"), "preserve-tmp\n")
                self.assertIsNone(sleeper.poll())

                sourced_cmd = """set -e
source "$1/deploy-local.sh"
trap cleanup_tmp EXIT
SCRIPT_RUNTIME_DIR="$2"
TMP_DIR="$3"
make_py_runtime
[[ "$SCRIPT_RUNTIME_DIR" != "$2" ]] || exit 1
out=$(run_py normalize-size 1G)
printf '%s\\n' "$out"
"""
                r_src = subprocess.run(
                    ["bash", "-c", sourced_cmd, "test", str(ROOT), str(caller_rt), str(caller_tmp)],
                    cwd=ROOT, env=dict(os.environ, TMPDIR=str(priv_tmp), MEGA2_DEPLOY_LANG="en", NO_COLOR="1", TERM="dumb"),
                    capture_output=True, text=True, timeout=60,
                )
                self.assertEqual(r_src.returncode, 0, r_src.stdout + r_src.stderr)
                self.assertEqual(r_src.stdout.strip(), "1073741824")
                self.assertEqual(list(caller_rt.iterdir()), [rt_sentinel])
                self.assertEqual(list(caller_tmp.iterdir()), [tmp_sentinel])
                self.assertEqual(rt_sentinel.read_text(encoding="utf-8"), "preserve-rt\n")
                self.assertEqual(tmp_sentinel.read_text(encoding="utf-8"), "preserve-tmp\n")
                self.assertEqual(list(priv_tmp.iterdir()), [])
            finally:
                sleeper.terminate()
                sleeper.wait(timeout=10)

    def test_sticky_tmpdir_with_bsd_stat_format(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            sticky = work / "sticky-tmp"
            sticky.mkdir()
            os.chmod(sticky, 0o1777)
            bad = work / "bad-tmp"
            bad.mkdir()
            os.chmod(bad, 0o770)

            py_dir = str(Path(sys.executable).resolve().parent)
            if sys.platform == "darwin" and Path("/usr/bin/stat").is_file():
                stock_path = f"{py_dir}:/usr/bin:/bin:/usr/sbin:/sbin"
                self.assertEqual(shutil.which("stat", path=stock_path), "/usr/bin/stat")
                r_sticky = subprocess.run(
                    [str(ROOT / "deploy-local.sh"), "--self-test"],
                    cwd=ROOT,
                    env=dict(os.environ, PATH=stock_path, TMPDIR=str(sticky), MEGA2_DEPLOY_LANG="en", NO_COLOR="1", TERM="dumb"),
                    capture_output=True, text=True, timeout=60,
                )
                self.assertEqual(r_sticky.returncode, 0, r_sticky.stdout + r_sticky.stderr)
                self.assertEqual(list(sticky.iterdir()), [])
                unset_env = dict(os.environ, PATH=stock_path, MEGA2_DEPLOY_LANG="en", NO_COLOR="1", TERM="dumb")
                unset_env.pop("TMPDIR", None)
                r_unset = subprocess.run(
                    [str(ROOT / "deploy-local.sh"), "--self-test"],
                    cwd=ROOT, env=unset_env, capture_output=True, text=True, timeout=60,
                )
                self.assertEqual(r_unset.returncode, 0, r_unset.stdout + r_unset.stderr)
                r_bad = subprocess.run(
                    [str(ROOT / "deploy-local.sh"), "--self-test"],
                    cwd=ROOT,
                    env=dict(os.environ, PATH=stock_path, TMPDIR=str(bad), MEGA2_DEPLOY_LANG="en", NO_COLOR="1", TERM="dumb"),
                    capture_output=True, text=True, timeout=60,
                )
                self.assertNotEqual(r_bad.returncode, 0, r_bad.stdout + r_bad.stderr)
                self.assertIn("unsafe TMPDIR", r_bad.stdout + r_bad.stderr)

            helper_py = work / "fake_stat.py"
            helper_py.write_text(
                "import os, sys\n"
                "if len(sys.argv) >= 4 and sys.argv[1] == '-f':\n"
                "    mode = os.stat(sys.argv[3]).st_mode\n"
                "    if sys.argv[2] == '%Mp%Lp':\n"
                "        print(f'{mode & 0o7777:04o}')\n"
                "        sys.exit(0)\n"
                "    if sys.argv[2] == '%Lp':\n"
                "        print(f'{mode & 0o0777:03o}')\n"
                "        sys.exit(0)\n"
                "os.execv(os.environ['REAL_STAT'], [os.environ['REAL_STAT'], *sys.argv[1:]])\n",
                encoding="utf-8",
            )
            fake_bin = work / "bin"
            fake_bin.mkdir(mode=0o755)
            fake_stat = fake_bin / "stat"
            fake_stat.write_text(
                "#!/bin/sh\n"
                "exec \"$PYTHON_BIN\" -I -B \"$HELPER_PY\" \"$@\"\n",
                encoding="utf-8",
            )
            fake_stat.chmod(0o755)
            shim_env = dict(
                os.environ,
                PATH=str(fake_bin) + os.pathsep + os.environ["PATH"],
                PYTHON_BIN=sys.executable,
                HELPER_PY=str(helper_py),
                REAL_STAT=shutil.which("stat"),
                TMPDIR=str(sticky),
                MEGA2_DEPLOY_LANG="en",
                NO_COLOR="1",
                TERM="dumb",
            )
            r_shim = subprocess.run(
                [str(ROOT / "deploy-local.sh"), "--self-test"],
                cwd=ROOT, env=shim_env, capture_output=True, text=True, timeout=180,
            )
            self.assertEqual(r_shim.returncode, 0, r_shim.stdout + r_shim.stderr)
            self.assertEqual(list(sticky.iterdir()), [])
            r_shim_bad = subprocess.run(
                [str(ROOT / "deploy-local.sh"), "--self-test"],
                cwd=ROOT, env=dict(shim_env, TMPDIR=str(bad)), capture_output=True, text=True, timeout=60,
            )
            self.assertNotEqual(r_shim_bad.returncode, 0, r_shim_bad.stdout + r_shim_bad.stderr)
            self.assertIn("unsafe TMPDIR", r_shim_bad.stdout + r_shim_bad.stderr)

    def test_early_allocation_cleanup_on_chmod_failure_and_signals(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            priv_tmp = work / "priv-tmp"
            priv_tmp.mkdir(mode=0o700)
            priv_tmp.chmod(0o700)
            caller_rt = work / "caller-rt"
            caller_rt.mkdir(mode=0o700)
            caller_rt.chmod(0o700)
            rt_sentinel = caller_rt / "keep.txt"
            rt_sentinel.write_text("preserve-rt\n", encoding="utf-8")
            caller_tmp = work / "caller-tmp"
            caller_tmp.mkdir(mode=0o700)
            caller_tmp.chmod(0o700)
            tmp_sentinel = caller_tmp / "keep.txt"
            tmp_sentinel.write_text("preserve-tmp\n", encoding="utf-8")

            fake_bin = work / "bin"
            fake_bin.mkdir(mode=0o755)
            fake_chmod = fake_bin / "chmod"
            fake_chmod.write_text(
                "#!/bin/sh\n"
                "for arg in \"$@\"; do\n"
                "  case \"$arg\" in\n"
                "    */\"$CHMOD_PREFIX\"*)\n"
                "      if [ \"$CHMOD_MODE\" = fail ]; then\n"
                "        exit 1\n"
                "      fi\n"
                "      \"$REAL_CHMOD\" \"$@\" || exit $?\n"
                "      kill \"-$CHMOD_MODE\" \"$INSTALLER_PID\"\n"
                "      exit 0\n"
                "      ;;\n"
                "  esac\n"
                "done\n"
                "exec \"$REAL_CHMOD\" \"$@\"\n",
                encoding="utf-8",
            )
            fake_chmod.chmod(0o755)
            real_chmod = shutil.which("chmod")
            for target_prefix in ("deploy-local.", "deploy-local-py."):
                for mode, expected_rc in (("fail", 1), ("INT", 130), ("TERM", 143)):
                    with self.subTest(prefix=target_prefix, mode=mode):
                        env = dict(
                            os.environ,
                            PATH=str(fake_bin) + os.pathsep + os.environ["PATH"],
                            REAL_CHMOD=real_chmod,
                            CHMOD_PREFIX=target_prefix,
                            CHMOD_MODE=mode,
                            TMPDIR=str(priv_tmp),
                            SCRIPT_RUNTIME_DIR=str(caller_rt),
                            TMP_DIR=str(caller_tmp),
                            MEGA2_DEPLOY_LANG="en",
                            NO_COLOR="1",
                            TERM="dumb",
                        )
                        cmd = 'INSTALLER_PID=$$; export INSTALLER_PID; exec "$1/deploy-local.sh" --self-test'
                        r = subprocess.run(
                            ["bash", "-c", cmd, "test", str(ROOT)],
                            cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
                        )
                        self.assertEqual(r.returncode, expected_rc, r.stdout + r.stderr)
                        self.assertEqual(rt_sentinel.read_text(encoding="utf-8"), "preserve-rt\n")
                        self.assertEqual(tmp_sentinel.read_text(encoding="utf-8"), "preserve-tmp\n")
                        self.assertEqual(list(priv_tmp.iterdir()), [])


def shell_wrap(width, text):
    """Run the installer's own shell wrapper once with a fixed width."""
    proc = subprocess.run(
        ["bash", "-c", 'source "$1" >/dev/null 2>&1; tui_plain_wrap "$2"', "dl55-wrap", str(SH00), str(width)],
        input=text, capture_output=True, text=True, timeout=60, cwd=str(ROOT),
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


class ShellWrapTests(unittest.TestCase):
    def test_dl55_shell_wrap_expands_tabs_from_the_starting_column(self):
        import unicodedata

        def cells(line):
            return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in line)

        # 甲 ends at column 2; the tab advances to 8, so the three wide
        # characters that follow must fold instead of overflowing the row.
        for width in (10, 13, 14):
            with self.subTest(width=width):
                out = shell_wrap(width, "甲\t乙乙乙x")
                self.assertNotIn("\t", out)
                lines = out.splitlines()
                self.assertTrue(lines[0].startswith("甲      "), lines[0])
                self.assertTrue(all(cells(line) <= width for line in lines), lines)
                self.assertEqual("".join(line.strip() for line in lines).replace(" ", ""), "甲乙乙乙x")
        self.assertEqual(shell_wrap(10, "ab\tc"), "ab      c\n")
        self.assertEqual(shell_wrap(10, "\t甲"), "        甲\n")
        self.assertEqual(shell_wrap(10, "a\tb"), "a       b\n")


class WizardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name)
        self.web = ROOT / f"{PLATFORM}-megaui-compose.yml"
        self.storage = ROOT / f"{PLATFORM}-storage-only-compose.yml"

    def run_ui(self, arg, keys, **opts):
        auto_confirm = opts.pop("auto_confirm", True)
        if auto_confirm:
            expanded = []
            english = opts.get("language") == "en"
            prompts = (["Confirm image settings?", "Confirm application settings?", "Confirm volume settings?"]
                       if english else ["确认镜像设置？", "确认应用设置？", "确认数据卷设置？"])
            for prompt, key in keys:
                expanded.append((prompt, key))
                if prompt in ("部署设置", "Deployment settings") and key.strip() in ("", "1"):
                    expanded.extend((item, "\n") for item in prompts)
            keys = expanded
        result = run_terminal(self.work, arg, keys, **opts)
        self.assertFalse((self.work / "state").exists(), "pending choices wrote deployment state")
        return result

    def test_postgres_healthcheck_uses_tcp_and_requires_query_success(self):
        import json as _json
        fake_bin = self.work / "bin"
        fake_bin.mkdir()
        fake_psql = fake_bin / "psql"
        fake_psql.write_text("#!/bin/sh\n"
            "[ \"$*\" = '-h 127.0.0.1 -U test-user -d test-db -c SELECT 1' ] || exit 12\n"
            "[ \"$PGPASSWORD\" = test-password ] || exit 13\n"
            "exit \"$FAKE_PSQL_EXIT\"\n")
        fake_psql.chmod(0o755)
        env = dict(os.environ, PATH=str(fake_bin), POSTGRES_USER="test-user", POSTGRES_DB="test-db",
                   POSTGRES_PASSWORD="test-password")
        for platform in ("macos-orbstack", "linux"):
            for mode in ("megaui", "storage-only"):
                with self.subTest(platform=platform, mode=mode):
                    config = subprocess.check_output(
                        ["docker", "compose", "-f", str(ROOT / f"{platform}-{mode}-compose.yml"),
                         "config", "--format", "json"], text=True)
                    kind, command = _json.loads(config)["services"]["postgres"]["healthcheck"]["test"]
                    self.assertEqual(kind, "CMD-SHELL")
                    command = command.replace("$$", "$")
                    self.assertEqual(subprocess.run(["/bin/sh", "-c", command], env=dict(env, FAKE_PSQL_EXIT="0")).returncode, 0)
                    self.assertNotEqual(subprocess.run(["/bin/sh", "-c", command], env=dict(env, FAKE_PSQL_EXIT="42")).returncode, 0)

    def test_defaults_from_explicit_file(self):
        result = self.run_ui(self.web, [("部署设置", "\n"), ("是否启用 Mega2 OCI Registry", "\n"), ("是否启用 Artifact 存储", "\n"), ("哪些设备可以连接", "\n"), ("应用这些设置", "\n")])
        self.assertIn("APPLY megaui local create genedna/mega2:latest always", result)
        self.assertEqual([result.index(f"{i} / 3") for i in (1, 2, 3)], sorted(result.index(f"{i} / 3") for i in (1, 2, 3)))

    def test_required_confirmations_and_volume_edit(self):
        import json as _json
        root = self.work / "data"
        result = self.run_ui(self.web, [
            ("部署设置", "\n"), ("确认镜像设置？", "\n"),
            ("确认应用设置？", "\n"), ("确认数据卷设置？", "2\n"),
            ("数据卷宿主机目录", "2\n"), ("数据卷宿主机根目录", str(root) + "\n"),
            ("数据卷宿主机目录", "\n"), ("确认数据卷设置？", "\n"),
            ("是否启用 Mega2 OCI Registry", "\n"), ("是否启用 Artifact 存储", "\n"),
            ("哪些设备可以连接", "\n"), ("应用这些设置", "\n"),
        ], auto_confirm=False)
        prompts = ["确认镜像设置？", "确认应用设置？", "确认数据卷设置？",
                   "是否启用 Mega2 OCI Registry", "是否启用 Artifact 存储", "哪些设备可以连接", "应用这些设置"]
        self.assertEqual([result.index(p) for p in prompts], sorted(result.index(p) for p in prompts))
        self.assertIn(str(root / "rustfs"), result)
        line = next(l for l in result.splitlines() if l.startswith("APPLY_VOLUMES="))
        volumes = _json.loads(line.split("=", 1)[1])
        for service in ("rustfs", "postgres", "redis", "mega2"):
            self.assertEqual(volumes[service][0]["source"], str(root / service))
            self.assertEqual(volumes[service][0]["type"], "bind")

    def test_volume_confirmation_can_return_and_cancel(self):
        result = self.run_ui(self.storage, [
            ("部署设置", "\n"), ("确认镜像设置？", "\n"), ("确认应用设置？", "\n"),
            ("确认数据卷设置？", "3\n"), ("部署设置", "\n"),
            ("确认镜像设置？", "\n"), ("确认应用设置？", "\n"),
            ("确认数据卷设置？", "q\n"),
        ], auto_confirm=False)
        self.assertNotIn("是否启用 Mega2 OCI Registry", result)
        self.assertNotIn("APPLY ", result)

    def test_english_wizard_and_details(self):
        result = self.run_ui(self.web, [
            ("Deployment settings", "\n"), ("Enable Mega2 OCI Registry", "2\n"),
            ("Enable Artifact storage", "1\n"), ("Which devices can connect?", "\n"),
            ("Apply these settings?", "4\n"), ("Apply these settings?", "\n"),
        ], language="en", pipe=True)
        body = result[result.index("Local deployment"):]
        self.assertNotRegex(body, r"[\u4e00-\u9fff]")
        self.assertIn("Configuration details", body)
        self.assertIn("OCI=false ARTIFACTS=true", body)

    def test_english_external_access_and_invalid_image(self):
        result = self.run_ui(self.web, [
            ("Deployment settings", "2\n"), ("Deployment images", "2\n"), ("Mega2 image [", "bad tag\n"),
            ("Mega2 image [", "\n"), ("Deployment images", "\n"), ("Deployment settings", "\n"),
            ("Enable Mega2 OCI Registry", "1\n"), ("Enable Artifact storage", "2\n"),
            ("Which devices can connect?", "2\n"), ("Local IPv4 address for Nginx", "\n"),
            ("Domain name", "mega.example\n"), ("Customize external Nginx ports?", "\n"),
            ("Apply these settings?", "4\n"), ("Apply these settings?", "\n"),
        ], language="en")
        body = result[result.index("Local deployment"):]
        self.assertNotRegex(body, r"[\u4e00-\u9fff]")
        self.assertIn("Image references cannot contain whitespace.", body)
        self.assertIn("https://mega.example:9443", body)
        self.assertIn("OCI=true ARTIFACTS=false", body)

    def test_english_preset_can_cancel_rebuild(self):
        result = self.run_ui(self.storage, [
            ("Deployment settings", "\n"), ("Enable Mega2 OCI Registry", "\n"),
            ("Enable Artifact storage", "\n"), ("Which devices can connect?", "\n"),
            ("Apply these settings?", "\n"),
        ], language="en", preset=True, existing=True)
        self.assertNotIn("Select language", result)
        self.assertIn("Installation canceled.", result)
        self.assertNotIn("APPLY ", result)

    def test_registry_choice_survives_back_navigation(self):
        result = self.run_ui(self.storage, [
            ("部署设置", "\n"), ("是否启用 Mega2 OCI Registry", "2\n"), ("是否启用 Artifact 存储", "\n"), ("哪些设备可以连接", "\n"),
            ("应用这些设置", "3\n"), ("部署设置", "\n"), ("是否启用 Mega2 OCI Registry", "\n"),
            ("是否启用 Artifact 存储", "\n"), ("哪些设备可以连接", "\n"), ("应用这些设置", "\n")])
        self.assertRegex(result, r"OCI Registry +关闭")
        self.assertIn("OCI=false ARTIFACTS=true", result)

    def test_registry_can_enable_from_disabled_compose(self):
        custom = self.work / "disabled.yml"
        custom.write_text(self.web.read_text().replace('${MEGA_OCI__ENABLED:-true}', '"false"'))
        for key, expected in [("\n", "false"), ("1\n", "true")]:
            with self.subTest(expected=expected):
                result = self.run_ui(custom, [("部署设置", "\n"), ("是否启用 Mega2 OCI Registry", key),
                    ("是否启用 Artifact 存储", "\n"), ("哪些设备可以连接", "\n"), ("应用这些设置", "\n")])
                self.assertIn("OCI=" + expected, result)

    def test_oci_layer_limit_defaults_to_1g_and_is_configurable(self):
        default = self.run_ui(self.storage, [("部署设置", "\n"), ("是否启用 Mega2 OCI Registry", "\n"),
            ("是否启用 Artifact 存储", "\n"), ("哪些设备可以连接", "\n"), ("应用这些设置", "\n")])
        self.assertIn("单层上限 1 GiB", default)
        self.assertIn("OCI=true ARTIFACTS=true OCI_MAX=\n", default)
        custom = self.run_ui(self.web, [
            ("Deployment settings", "\n"), ("Enable Mega2 OCI Registry", "3\n"),
            ("Largest image layer", "2T\n"), ("Largest image layer", "4G\n"),
            ("Enable Artifact storage", "\n"), ("Which devices can connect?", "\n"),
            ("Apply these settings?", "4\n"), ("Apply these settings?", "\n"),
        ], language="en", preset=True)
        self.assertNotRegex(custom.split("OCI=", 1)[0], r"[一-鿿]")
        self.assertIn("The layer limit must be between 1M and 64G.", custom)
        self.assertIn("layer limit 4 GiB", custom)
        self.assertIn("4 GiB (4294967296 bytes)", custom)
        self.assertIn("OCI=true ARTIFACTS=true OCI_MAX=4294967296", custom)
        preset = self.run_ui(self.storage, [("部署设置", "\n"), ("是否启用 Mega2 OCI Registry", "\n"),
            ("是否启用 Artifact 存储", "\n"), ("哪些设备可以连接", "\n"), ("应用这些设置", "\n")],
            extra_env={"MEGA2_OCI_MAX_LAYER_SIZE": "512M"})
        self.assertIn("OCI_MAX=536870912", preset)
        disabled = self.run_ui(self.storage, [("部署设置", "\n"), ("是否启用 Mega2 OCI Registry", "2\n"),
            ("是否启用 Artifact 存储", "\n"), ("哪些设备可以连接", "\n"), ("应用这些设置", "\n")],
            extra_env={"MEGA2_OCI_MAX_LAYER_SIZE": "512M"})
        self.assertIn("OCI=false ARTIFACTS=true OCI_MAX=\n", disabled)

    def test_artifact_setting_is_independent_and_retained(self):
        for stack in (self.web, self.storage):
            with self.subTest(stack=stack.name):
                result = self.run_ui(stack, [
                    ("部署设置", "\n"), ("是否启用 Mega2 OCI Registry", "1\n"), ("是否启用 Artifact 存储", "2\n"),
                    ("哪些设备可以连接", "\n"), ("应用这些设置", "3\n"), ("部署设置", "\n"),
                    ("是否启用 Mega2 OCI Registry", "\n"), ("是否启用 Artifact 存储", "\n"),
                    ("哪些设备可以连接", "\n"), ("应用这些设置", "\n")])
                self.assertRegex(result, r"Artifact 存储 +关闭（保留已有数据）")
                self.assertIn("OCI=true ARTIFACTS=false", result)

    def test_artifacts_can_enable_from_disabled_compose(self):
        custom = self.work / "artifacts-disabled.yml"
        custom.write_text(self.storage.read_text().replace('${MEGA_ARTIFACTS__ENABLED:-true}', '"false"'))
        for choice, expected in [("\n", "false"), ("1\n", "true")]:
            with self.subTest(expected=expected):
                result = self.run_ui(custom, [
                    ("部署设置", "\n"), ("是否启用 Mega2 OCI Registry", "2\n"),
                    ("是否启用 Artifact 存储", choice), ("哪些设备可以连接", "\n"), ("应用这些设置", "\n")])
                self.assertIn("OCI=false ARTIFACTS=" + expected, result)

    def test_return_to_settings_retains_images(self):
        result = self.run_ui(None, [("选择部署内容", "2\n"), ("部署设置", "2\n"), ("部署镜像", "2\n"),
            ("mega2 镜像 [", "local-dev\n"), ("部署镜像", "3\n"), ("拉取策略", "2\n"),
            ("部署镜像", "\n"), ("部署设置", "\n"), ("是否启用 Mega2 OCI Registry", "\n"), ("是否启用 Artifact 存储", "\n"), ("哪些设备可以连接", "\n"), ("应用这些设置", "3\n"),
            ("部署设置", "\n"), ("是否启用 Mega2 OCI Registry", "\n"), ("是否启用 Artifact 存储", "\n"), ("哪些设备可以连接", "\n"), ("应用这些设置", "\n")], pipe=True)
        self.assertIn("APPLY storage local create genedna/mega2:local-dev missing", result)

    def test_external_with_custom_compose_defaults(self):
        custom = self.work / "shared.yml"
        custom.write_text(self.web.read_text().replace("git: 9443", "git: 9444").replace("image: nginx:stable-alpine", "image: nginx:custom"))
        result = self.run_ui(custom, [("部署设置", "\n"), ("是否启用 Mega2 OCI Registry", "\n"), ("是否启用 Artifact 存储", "\n"), ("哪些设备可以连接", "2\n"), ("本机 IPv4 地址", "\n"),
            ("访问域名", "mega.example\n"), ("自定义 Nginx 对外端口", "\n"), ("应用这些设置", "4\n"),
            ("应用这些设置", "\n")])
        self.assertIn("https://mega.example:9444", result)
        self.assertIn("APPLY megaui external create genedna/mega2:latest always 9444 mega.example nginx:custom", result)

    def test_external_defaults_to_private_domain(self):
        result = self.run_ui(self.web, [
            ("部署设置", "\n"), ("是否启用 Mega2 OCI Registry", "\n"),
            ("是否启用 Artifact 存储", "\n"), ("哪些设备可以连接", "2\n"),
            ("本机 IPv4 地址", "\n"), ("访问域名", "\n"),
            ("自定义 Nginx 对外端口", "\n"), ("应用这些设置", "\n"),
        ])
        self.assertIn("https://workspace.mega2.internal:8443", result)
        self.assertIn("workspace.mega2.internal 解析到 192.0.2.9", result)
        self.assertIn("安装程序不会自动配置解析", result)
        self.assertIn("9443 workspace.mega2.internal nginx:stable-alpine", result)

    def test_external_can_explicitly_keep_ip_when_returning(self):
        result = self.run_ui(self.web, [
            ("部署设置", "\n"), ("是否启用 Mega2 OCI Registry", "\n"),
            ("是否启用 Artifact 存储", "\n"), ("哪些设备可以连接", "2\n"),
            ("本机 IPv4 地址", "\n"), ("访问域名", "-\n"),
            ("自定义 Nginx 对外端口", "\n"), ("应用这些设置", "2\n"),
            ("哪些设备可以连接", "\n"), ("本机 IPv4 地址", "\n"),
            ("访问域名", "\n"), ("自定义 Nginx 对外端口", "\n"),
            ("应用这些设置", "\n"),
        ])
        self.assertIn("https://192.0.2.9:8443", result)
        self.assertIn("9443  nginx:stable-alpine", result)

    def test_cancel_rebuild_by_default(self):
        result = self.run_ui(self.storage, [("部署设置", "\n"), ("是否启用 Mega2 OCI Registry", "\n"), ("是否启用 Artifact 存储", "\n"), ("哪些设备可以连接", "\n"), ("应用这些设置", "\n")], existing=True)
        self.assertRegex(result, r"数据卷 +保留")
        self.assertNotIn("APPLY ", result)

    def test_existing_bind_mounts_are_treated_as_kept_data(self):
        data_root = self.work / "existing-data"
        data_root.mkdir()
        result = self.run_ui(self.web, [
            ("部署设置", "\n"), ("是否启用 Mega2 OCI Registry", "\n"),
            ("是否启用 Artifact 存储", "\n"), ("哪些设备可以连接", "\n"),
            ("应用这些设置", "\n"),
        ], existing=True, extra_env={"WIZARD_NAMED_VOLUMES": "0", "MEGA2_DATA_DIR": str(data_root)})
        self.assertRegex(result, r"数据卷 +保留")
        self.assertIn(str(data_root / "postgres"), result)
        self.assertNotIn("APPLY ", result)

    def test_saved_bind_mounts_are_kept_without_existing_containers(self):
        import json as _json
        project = next(line.split(":", 1)[1].strip() for line in self.web.read_text().splitlines()
                       if line.startswith("name:"))
        saved = self.work / "state" / "secrets" / project / "deploy-local.compose.yml"
        saved.parent.mkdir(parents=True)
        data_root = self.work / "existing-data"
        # Saved deploy-local.compose.yml is a standalone JSON Compose document.
        # The wizard loads that document directly, so the fixture must include
        # the rendered services and images, not only the bind mounts.
        config = _json.loads(subprocess.check_output(
            ["docker", "compose", "-f", str(self.web), "config", "--format", "json"],
            text=True))
        for name, target in (("rustfs", "/data"), ("postgres", "/var/lib/postgresql"),
                             ("redis", "/data"), ("mega2", "/var/lib/mega2")):
            config["services"][name]["volumes"] = [
                {"type": "bind", "source": str(data_root / name), "target": target}
            ]
        saved.write_text(_json.dumps(config))
        result = run_terminal(self.work, self.web, [
            ("部署设置", "\n"), ("确认镜像设置？", "\n"), ("确认应用设置？", "\n"),
            ("确认数据卷设置？", "\n"), ("是否启用 Mega2 OCI Registry", "\n"),
            ("是否启用 Artifact 存储", "\n"), ("哪些设备可以连接", "\n"),
            ("应用这些设置", "q\n"),
        ])
        self.assertRegex(result, r"数据卷 +保留")
        self.assertIn(str(data_root / "postgres"), result)
        self.assertNotIn("APPLY ", result)

    def test_failed_wipe_confirmation_preserves_volumes(self):
        result = self.run_ui(self.storage, [("部署设置", "4\n"), ("清空并重新初始化", "2\n"), ("输入 wipe", "no\n"),
            ("部署设置", "\n"), ("是否启用 Mega2 OCI Registry", "\n"), ("是否启用 Artifact 存储", "\n"), ("哪些设备可以连接", "\n"), ("应用这些设置", "1\n")], existing=True)
        self.assertIn("APPLY storage local keep", result)

    def test_change_stack_then_quit_from_access(self):
        result = self.run_ui(None, [("选择部署内容", "\n"), ("部署设置", "5\n"), ("选择部署内容", "2\n"),
            ("切换部署内容将放弃", "2\n"), ("部署设置", "\n"), ("是否启用 Mega2 OCI Registry", "\n"), ("是否启用 Artifact 存储", "\n"), ("哪些设备可以连接", "q\n")])
        self.assertIn("Mega2 存储服务  ·", result)
        self.assertNotIn("APPLY ", result)

    def test_english_custom_volume_directories(self):
        import json as _json
        data_root = self.work / "data-root"
        custom_rustfs = self.work / "fast-rustfs"
        result = self.run_ui(self.web, [
            ("Deployment settings", "4\n"),
            ("Host volume directories", "2\n"),
            ("Host data root directory", str(data_root) + "\n"),
            ("Host volume directories", "3\n"),
            ("RustFS host volume directory", str(custom_rustfs) + "\n"),
            ("Host volume directories", "\n"),
            ("Deployment settings", "\n"),
            ("Enable Mega2 OCI Registry", "\n"),
            ("Enable Artifact storage", "\n"),
            ("Which devices can connect?", "\n"),
            ("Apply these settings?", "4\n"),
            ("Apply these settings?", "\n"),
        ], language="en")
        body = result[result.index("Local deployment"):]
        self.assertNotRegex(body, r"[\u4e00-\u9fff]")
        self.assertIn("Configuration details", body)
        self.assertIn(str(custom_rustfs), body)
        self.assertFalse(data_root.exists(), "wizard created host dirs before confirmation")
        self.assertFalse(custom_rustfs.exists(), "wizard created rustfs dir before confirmation")
        line = next(l for l in body.splitlines() if l.startswith("APPLY_VOLUMES="))
        vols = _json.loads(line.split("=", 1)[1])
        self.assertEqual(vols["rustfs"], [{"type": "bind", "source": str(custom_rustfs), "target": "/data"}])
        self.assertEqual(vols["postgres"], [{"type": "bind", "source": str(data_root / "postgres"), "target": "/var/lib/postgresql"}])
        self.assertEqual(vols["redis"], [{"type": "bind", "source": str(data_root / "redis"), "target": "/data"}])
        self.assertEqual(vols["mega2"], [{"type": "bind", "source": str(data_root / "mega2"), "target": "/var/lib/mega2"}])

    def test_volume_env_overrides_and_partial_default(self):
        import json as _json
        data_root = self.work / "env-root"
        custom_pg = self.work / "env-pg"
        result = self.run_ui(self.storage, [
            ("部署设置", "\n"),
            ("是否启用 Mega2 OCI Registry", "\n"),
            ("是否启用 Artifact 存储", "\n"),
            ("哪些设备可以连接", "\n"),
            ("应用这些设置", "\n"),
        ], extra_env={
            "MEGA2_DATA_DIR": str(data_root),
            "MEGA2_POSTGRES_DIR": str(custom_pg),
            "MEGA2_MEGA2_DATA_DIR": "default",
        })
        self.assertFalse(data_root.exists())
        line = next(l for l in result.splitlines() if l.startswith("APPLY_VOLUMES="))
        vols = _json.loads(line.split("=", 1)[1])
        self.assertEqual(vols["rustfs"], [{"type": "bind", "source": str(data_root / "rustfs"), "target": "/data"}])
        self.assertEqual(vols["postgres"], [{"type": "bind", "source": str(custom_pg), "target": "/var/lib/postgresql"}])
        self.assertEqual(vols["redis"], [{"type": "bind", "source": str(data_root / "redis"), "target": "/data"}])
        self.assertEqual(vols["mega2"], [{"type": "volume", "source": "mega2-data", "target": "/var/lib/mega2"}])

    def test_english_test_account_and_ssh_wizard(self):
        pubkey = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA alice@example.com"
        result = self.run_ui(self.web, [
            ("Deployment settings", "3\n"),
            ("MegaUI settings", "8\n"),
            ("Test account settings", "3\n"),
            ("Test username (Cedar & Git principal)", "alice\n"),
            ("Test account settings", "4\n"),
            ("Test account email", "alice@example.com\n"),
            ("Test account settings", "5\n"),
            ("Test account password", "secret1234\n"),
            ("Test account settings", "6\n"),
            ("SSH public key (path", pubkey + "\n"),
            ("Test account settings", "1\n"),
            ("MegaUI settings", "9\n"),
            ("Git SSH service settings", "3\n"),
            ("SSH port (1024-65535)", "2225\n"),
            ("Git SSH service settings", "1\n"),
            ("MegaUI settings", "1\n"),
            ("Deployment settings", "\n"),
            ("Enable Mega2 OCI Registry", "\n"),
            ("Enable Artifact storage", "\n"),
            ("Which devices can connect?", "2\n"),
            ("Local IPv4 address for Nginx", "\n"),
            ("Domain name", "\n"),
            ("Customize external Nginx ports?", "y\n"),
            ("Web HTTPS", "\n"),
            ("Git/API HTTPS", "\n"),
            ("Object HTTPS", "\n"),
            ("Git SSH [", "2226\n"),
            ("Apply these settings?", "\n"),
        ], language="en", preset=True)
        body = result.split("OCI=", 1)[0]
        self.assertNotRegex(body, r"[\u4e00-\u9fff]")
        ta = next(l for l in result.splitlines() if l.startswith("APPLY_TEST_ACCOUNT="))
        ssh = next(l for l in result.splitlines() if l.startswith("APPLY_SSH="))
        self.assertEqual(ta, "APPLY_TEST_ACCOUNT=true:0:alice:alice@example.com:1:1")
        self.assertTrue(ssh.startswith("APPLY_SSH=true:12222:2226:"), ssh)
        self.assertIn("service,multi,http,ssh,", ssh)
        self.assertTrue(ssh.endswith(":true"), ssh)

    def test_feishu_compose_disables_test_account(self):
        feishu = self.work / "feishu.yml"
        feishu.write_text(self.web.read_text().replace(
            "      MEGA_SITE_NAME:",
            '      FEISHU_APP_ID: "cli_test"\n      MEGA_SITE_NAME:',
        ))
        result = self.run_ui(feishu, [
            ("部署设置", "\n"),
            ("是否启用 Mega2 OCI Registry", "\n"),
            ("是否启用 Artifact 存储", "\n"),
            ("哪些设备可以连接", "\n"),
            ("应用这些设置", "\n"),
        ])
        ta = next(l for l in result.splitlines() if l.startswith("APPLY_TEST_ACCOUNT="))
        ssh = next(l for l in result.splitlines() if l.startswith("APPLY_SSH="))
        self.assertTrue(ta.startswith("APPLY_TEST_ACCOUNT=false:1:"), ta)
        self.assertTrue(ssh.startswith("APPLY_SSH=true:2222::"), ssh)
        self.assertIn("service,multi,http,ssh,", ssh)

    def test_storage_only_ssh_opt_in_keeps_receive_pack_false(self):
        result = self.run_ui(self.storage, [
            ("部署设置", "3\n"),
            ("Mega2 存储服务设置", "3\n"),
            ("Git SSH 服务配置", "2\n"),
            ("Git SSH 服务配置", "3\n"),
            ("SSH 端口（1024–65535）", "2227\n"),
            ("Git SSH 服务配置", "1\n"),
            ("Mega2 存储服务设置", "1\n"),
            ("部署设置", "\n"),
            ("是否启用 Mega2 OCI Registry", "\n"),
            ("是否启用 Artifact 存储", "\n"),
            ("哪些设备可以连接", "\n"),
            ("应用这些设置", "\n"),
        ])
        ta = next(l for l in result.splitlines() if l.startswith("APPLY_TEST_ACCOUNT="))
        ssh = next(l for l in result.splitlines() if l.startswith("APPLY_SSH="))
        self.assertTrue(ta.startswith("APPLY_TEST_ACCOUNT=false:0:"), ta)
        self.assertTrue(ssh.startswith("APPLY_SSH=true:2227::"), ssh)
        self.assertIn("service,multi,http,ssh,", ssh)
        self.assertTrue(ssh.endswith(":false"), ssh)

    def test_test_account_env_overrides_and_disable(self):
        disabled = self.run_ui(self.web, [
            ("部署设置", "\n"),
            ("是否启用 Mega2 OCI Registry", "\n"),
            ("是否启用 Artifact 存储", "\n"),
            ("哪些设备可以连接", "\n"),
            ("应用这些设置", "\n"),
        ], extra_env={"MEGA2_TEST_ACCOUNT": "false", "MEGA2_SSH_ENABLED": "false"})
        ta_off = next(l for l in disabled.splitlines() if l.startswith("APPLY_TEST_ACCOUNT="))
        ssh_off = next(l for l in disabled.splitlines() if l.startswith("APPLY_SSH="))
        self.assertTrue(ta_off.startswith("APPLY_TEST_ACCOUNT=false:0:"), ta_off)
        self.assertTrue(ssh_off.startswith("APPLY_SSH=false:::"), ssh_off)
        self.assertNotIn("multi", ssh_off)

        configured = self.run_ui(self.web, [
            ("部署设置", "\n"),
            ("是否启用 Mega2 OCI Registry", "\n"),
            ("是否启用 Artifact 存储", "\n"),
            ("哪些设备可以连接", "\n"),
            ("应用这些设置", "\n"),
        ], extra_env={
            "MEGA2_TEST_USER": "devuser",
            "MEGA2_TEST_EMAIL": "dev@example.com",
            "MEGA2_TEST_PASSWORD": "password123",
            "MEGA2_SSH_PORT": "2228",
        })
        ta_on = next(l for l in configured.splitlines() if l.startswith("APPLY_TEST_ACCOUNT="))
        ssh_on = next(l for l in configured.splitlines() if l.startswith("APPLY_SSH="))
        self.assertEqual(ta_on, "APPLY_TEST_ACCOUNT=true:0:devuser:dev@example.com:1:0")
        self.assertTrue(ssh_on.startswith("APPLY_SSH=true:2228::"), ssh_on)
        self.assertIn("service,multi,http,ssh,", ssh_on)
        self.assertTrue(ssh_on.endswith(":true"), ssh_on)


OPS = ROOT / "scripts" / "deploy_local" / "sh_40_ops.sh"

# Stand-in for manifest.py hold-session. It records its argv, publishes the
# canonical override like a prepared first deploy (or refuses with a drift
# error), then keeps the fifo session open until the guard releases it.
PIN_HELPER = r'''
import json, os, sys, time
from pathlib import Path
args = sys.argv[1:]
with open(os.environ["CALLS_LOG"], "a", encoding="utf-8") as handle:
    handle.write(json.dumps(args) + "\n")
if args[0] == "compose-override":
    if os.environ.get("AUTH_OVERRIDE") == "1":
        path = Path(args[args.index("--authority-root") + 1]) / "authority-compose.override.yml"
        path.write_text("services:\n  mega2:\n    volumes: []\n", encoding="utf-8")
        print(path)
        sys.exit(0)
    sys.exit(3)
ready = Path(args[args.index("--ready") + 1])
fifo = args[args.index("--release-fifo") + 1]
root = Path(args[args.index("--authority-root") + 1])
mode = os.environ.get("HELPER_MODE", "ok")
if mode == "drift":
    ready.write_text(json.dumps({"error": {"code": "IMAGE_DRIFT_BLOCKED", "message": "ref drifted"}}) + "\n", encoding="utf-8")
    sys.exit(3)
if mode == "missing-override":
    ready.write_text("ok\n", encoding="utf-8")
else:
    (root / "pinned-images-override.yml").write_text("services: {}\n", encoding="utf-8")
    time.sleep(float(os.environ.get("HELPER_DELAY", "0")))
    ready.write_text("ok\n", encoding="utf-8")
text = open(fifo).read()
sys.exit(0 if text == "release\n" else 9)
'''

# The wizard's docker_compose and tui_run with a fixed rendered model. The
# render is recorded so a test can prove it ran without the pinned override;
# every other call records the slot variables the wizard would merge and
# the argv it received. UP_ARGS is replaced with the guarded `up` argv.
PIN_HARNESS = r'''
set -u
ROOT="$1"; WORK="$2"
export PROJECT=alpha
export DEPLOY_DIR="$ROOT/deploy" MEGA2_DEPLOY_DIR="$ROOT/deploy"
export TMPDIR="$ROOT/tmp" DL15_HOLD_READY_TIMEOUT=20 CALLS_LOG="$ROOT/calls.log"
export TUI_LOG="$ROOT/tui.log"
mkdir -p "$DEPLOY_DIR/secrets/alpha" "$TMPDIR"
: >"$TUI_LOG"
: >"$CALLS_LOG"
COMPOSE_FILE="$ROOT/base.yml"
COMPOSE_DIR="$ROOT"
EXTRA_COMPOSE_FILE="$ROOT/extra.yml"
EXTRA_BOOTSTRAP_COMPOSE="$ROOT/bootstrap.yml"
DL06_LABELS_FILE="$DL06_INITIAL"
DL59_PULL_NEVER_FILE="$DL59_INITIAL"
COMPOSE_UP_PULL="$PULL_SUPPORT"
DEPLOY_PULL_POLICY=always
if [[ "$MANIFEST" == 1 ]]; then printf '%s\n' '{}' >"$DEPLOY_DIR/secrets/alpha/deployment-manifest.json"; fi
docker_compose() {
  if [[ "${1:-}" == config ]]; then
    printf 'CONFIG DL59=%s BOOT=%s DL06=%s EXTRA=%s\n' "${DL59_PULL_NEVER_FILE:-}" "${EXTRA_BOOTSTRAP_COMPOSE:-}" "${DL06_LABELS_FILE:-}" "${EXTRA_COMPOSE_FILE:-}" >>"$ROOT/calls.log"
    printf '%s\n' '{"services":{"mega2":{"image":"genedna/mega2@sha256:aaaa","environment":{}},"postgres":{"image":"postgres:18","volumes":[]},"job":{"build":"."}}}'
    return 0
  fi
  printf 'COMPOSE DL59=%s BOOT=%s DL06=%s :: %s\n' "${DL59_PULL_NEVER_FILE:-}" "${EXTRA_BOOTSTRAP_COMPOSE:-}" "${DL06_LABELS_FILE:-}" "$*" >>"$ROOT/calls.log"
  return "${UP_RC:-0}"
}
tui_run() { "$@"; }
apply_stack() { :; }
source "$WORK/scripts/deploy_local/sh_40_ops.sh"
dl15_manifest_py() { printf '%s\n' "$ROOT/helper.py"; }
: # the DEBUG trap wraps the three wizard functions above
rc=0
tui_run docker_compose UP_ARGS || rc=$?
echo "rc=$rc"
printf 'AFTER DL59=%s BOOT=%s DL06=%s\n' "${DL59_PULL_NEVER_FILE:-}" "${EXTRA_BOOTSTRAP_COMPOSE:-}" "${DL06_LABELS_FILE:-}"
'''


class PinnedWizardGuardTests(unittest.TestCase):
    """The installer's guarded up renders the active refs, lets hold-session
    preflight and prepare the pins, and only then starts from the canonical
    override with --pull never (F2 handoff for DL-87 / DL-120 / DL-126)."""

    REFS = {"mega2": "genedna/mega2@sha256:aaaa", "postgres": "postgres:18"}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="dl15-pinned-")
        self.root = Path(self.tmp.name)
        self.deploy = self.root / "deploy"
        self.authority_root = self.deploy / "secrets" / "alpha"
        self.authority_root.mkdir(parents=True, mode=0o700)
        (self.root / "tmp").mkdir(mode=0o700)
        (self.root / "helper.py").write_text(PIN_HELPER, encoding="utf-8")
        self.override = self.authority_root / "pinned-images-override.yml"
        self.authority_override = self.authority_root / "authority-compose.override.yml"
        self.bootstrap = self.root / "bootstrap.yml"

    def tearDown(self):
        self.tmp.cleanup()

    def env(self, **extra):
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.root),
            "TMPDIR": str(self.root / "tmp"),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        env.update({key: str(value) for key, value in extra.items()})
        return env

    def run_guard(self, up_args, *, mode="ok", pull_support=1, manifest=0, dl59="", labels="",
                  accept=None, delay=None, env=None):
        env = self.env(
            AUTH_OVERRIDE=int(manifest), HELPER_MODE=mode, PULL_SUPPORT=pull_support, MANIFEST=int(manifest),
            DL59_INITIAL=dl59, DL06_INITIAL=labels,
        )
        if accept is not None:
            env["MEGA2_ACCEPT_IMAGE_DRIFT"] = str(accept)
        if delay is not None:
            env["HELPER_DELAY"] = str(delay)
        if env:
            env.update(env)
        script = PIN_HARNESS.replace("UP_ARGS", up_args)
        proc = subprocess.run(
            ["bash", "-c", script, "dl15-pinned", str(self.root), str(ROOT)],
            env=env, capture_output=True, text=True, timeout=90, stdin=subprocess.DEVNULL,
        )
        calls = (self.root / "calls.log").read_text(encoding="utf-8").splitlines() if (self.root / "calls.log").exists() else []
        helper_calls = [json.loads(line) for line in calls if line.startswith("[")]
        return proc, [line for line in calls if not line.startswith("[")], helper_calls

    def hold_session(self, helper_calls):
        sessions = [call for call in helper_calls if call and call[0] == "hold-session"]
        self.assertEqual(len(sessions), 1, helper_calls)
        return sessions[0]

    def value(self, argv, flag):
        return argv[argv.index(flag) + 1]

    def test_dl87_first_guarded_up_pins_before_start_and_never_pulls(self):
        proc, calls, helper_calls = self.run_guard("up -d --wait --pull always mega2", delay=0.3)
        self.assertEqual(proc.stdout.splitlines(), [
            "rc=0", "AFTER DL59= BOOT=%s DL06=" % self.bootstrap,
        ], proc.stderr + proc.stdout)
        session = self.hold_session(helper_calls)
        # The refs come from the model rendered without the pinned override.
        self.assertEqual(json.loads(self.value(session, "--config-refs")), self.REFS)
        files = [session[i + 1] for i, item in enumerate(session) if item == "--compose-file"]
        self.assertEqual(files, [str(self.root / "base.yml"), str(self.root / "extra.yml"), str(self.bootstrap)])
        self.assertEqual(self.value(session, "--pull"), "always")
        self.assertEqual(self.value(session, "--op"), "deploy")
        self.assertEqual(self.value(session, "--project"), "alpha")
        self.assertEqual(self.value(session, "--authority-root"), str(self.authority_root))
        self.assertEqual(self.value(session, "--deploy-dir"), str(self.deploy))
        self.assertNotIn("--accept-image-drift", session)
        render = [line for line in calls if line.startswith("CONFIG ")]
        self.assertEqual(len(render), 1, calls)
        self.assertTrue(render[0].startswith("CONFIG DL59= BOOT=%s DL06= " % self.bootstrap), render[0])
        # Only after readiness does the up run, from the canonical override
        # appended last, with the earlier pull argument replaced by never.
        self.assertEqual([line for line in calls if line.startswith("COMPOSE ")], [
            "COMPOSE DL59=%s BOOT=%s DL06= :: up -d --wait --pull never mega2" % (self.override, self.bootstrap),
        ])
        self.assertTrue(self.override.exists())
        self.assertEqual(sorted(path.name for path in (self.root / "tmp").glob("dl15-hold.*")), [])

    def test_dl120_rerun_with_matching_refs_then_refuse_changed_ref_before_up(self):
        # Repeat with matching refs, then change one: the helper refuses and
        # the up never reaches Compose.
        proc, _calls, helper_calls = self.run_guard("up -d --wait --pull never mega2", dl59=self.override)
        self.assertEqual(proc.stdout.splitlines(), ["rc=0", "AFTER DL59=%s BOOT=%s DL06=" % (self.override, self.bootstrap)], proc.stderr)
        self.assertEqual(json.loads(self.value(self.hold_session(helper_calls), "--config-refs")), self.REFS)
        self.assertEqual(self.value(self.hold_session(helper_calls), "--pull"), "never")
        refused, calls, helper_calls = self.run_guard("up -d --wait --pull never mega2", mode="drift", dl59=self.override)
        self.assertEqual(refused.stdout.splitlines()[0], "rc=2")
        self.assertIn("IMAGE_DRIFT_BLOCKED", refused.stderr)
        self.assertEqual([line for line in calls if line.startswith("COMPOSE ")], [])
        self.assertEqual(refused.stdout.splitlines()[1], "AFTER DL59=%s BOOT=%s DL06=" % (self.override, self.bootstrap))
        self.assertEqual(sorted(path.name for path in (self.root / "tmp").glob("dl15-hold.*")), [])

    def test_dl120_drift_acceptance_is_forwarded_only_when_explicit(self):
        proc, _calls, helper_calls = self.run_guard("up -d --wait --pull always mega2", accept="1")
        self.assertEqual(proc.stdout.splitlines()[0], "rc=0", proc.stderr)
        self.assertIn("--accept-image-drift", self.hold_session(helper_calls))
        for value in ("", "true", "yes", "0"):
            with self.subTest(accept=value):
                proc, _calls, helper_calls = self.run_guard("up -d --wait --pull always mega2", accept=value)
                self.assertEqual(proc.stdout.splitlines()[0], "rc=0", proc.stderr)
                self.assertNotIn("--accept-image-drift", self.hold_session(helper_calls))

    def test_dl126_unsupported_up_pull_keeps_the_override_fallback(self):
        proc, calls, helper_calls = self.run_guard(
            "up -d --wait --force-recreate --pull=missing mega2 postgres", pull_support=0, dl59=self.root / "pull-never.yml",
        )
        self.assertEqual(proc.stdout.splitlines(), [
            "rc=0", "AFTER DL59=%s BOOT=%s DL06=" % (self.root / "pull-never.yml", self.bootstrap),
        ], proc.stderr)
        session = self.hold_session(helper_calls)
        self.assertEqual(self.value(session, "--pull"), "missing")
        # The wizard's own pull-never overlay stays a Compose input.
        self.assertIn(str(self.root / "pull-never.yml"), [session[i + 1] for i, item in enumerate(session) if item == "--compose-file"])
        ups = [line for line in calls if line.startswith("COMPOSE ")]
        self.assertEqual(len(ups), 1)
        # Without `up --pull` support the override's pull_policy never is the
        # capability fallback, so the earlier pull argument is dropped.
        self.assertTrue(ups[0].startswith("COMPOSE DL59=%s BOOT=%s DL06= :: up -d --wait --force-recreate mega2 postgres" % (
            self.override, self.bootstrap,
        )), ups[0])

    def test_dl15_unrenderable_refs_or_missing_override_abort_before_up(self):
        dead = subprocess.run(
            ["bash", "-c", 'source "$1"; PROJECT=alpha; dl15_manifest_py() { printf "%s\\n" /nonexistent; }; '
             'docker_compose() { return 1; }; rc=0; dl15_run_guarded deploy dl15_orig_tui_run docker_compose up -d || rc=$?; echo "rc=$rc"; '
             'docker_compose() { printf "not-json"; return 0; }; '
             'rc=0; dl15_run_guarded deploy dl15_orig_tui_run docker_compose up -d || rc=$?; echo "rc=$rc"',
             "dl15-pinned", str(OPS)],
            env=self.env(), capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(dead.stdout, "rc=2\nrc=2\n", dead.stderr)
        self.assertEqual(dead.stderr.count("active service image map could not be rendered"), 2)
        lost, calls, _helper = self.run_guard("up -d --wait mega2", mode="missing-override")
        self.assertEqual(lost.stdout.splitlines()[0], "rc=2")
        self.assertIn("pinned override was not published", lost.stderr)
        self.assertEqual([line for line in calls if line.startswith("COMPOSE ")], [])
        self.assertEqual(sorted(path.name for path in (self.root / "tmp").glob("dl15-hold.*")), [])

    def test_dl15_wipe_keeps_the_generic_hold_without_refs(self):
        proc, calls, helper_calls = self.run_guard("down -v --remove-orphans", dl59=self.override)
        self.assertEqual(proc.stdout.splitlines(), [
            "rc=0", "AFTER DL59=%s BOOT=%s DL06=" % (self.override, self.bootstrap),
        ], proc.stderr)
        session = self.hold_session(helper_calls)
        self.assertEqual(self.value(session, "--op"), "wipe")
        for flag in ("--config-refs", "--compose-file", "--pull", "--accept-image-drift"):
            self.assertNotIn(flag, session)
        self.assertEqual([line.split(" :: ", 1)[1] for line in calls if line.startswith("COMPOSE ")], ["down -v --remove-orphans"])
        self.assertEqual([line for line in calls if line.startswith("CONFIG ")], [])

    def test_dl15_authority_override_keeps_a_slot_beside_bootstrap_and_pins(self):
        proc, calls, _helper = self.run_guard("up -d --wait --pull always mega2", manifest=1, dl59=self.override)
        self.assertEqual(proc.stdout.splitlines(), [
            "rc=0", "AFTER DL59=%s BOOT=%s DL06=" % (self.override, self.bootstrap),
        ], proc.stderr)
        self.assertTrue(self.authority_override.exists())
        # Bootstrap and the canonical override keep their slots; the authority
        # override takes the remaining one and releases it after the call.
        self.assertEqual([line for line in calls if line.startswith("COMPOSE ")], [
            "COMPOSE DL59=%s BOOT=%s DL06=%s :: up -d --wait --pull never mega2" % (
                self.override, self.bootstrap, self.authority_override,
            ),
        ])
        render = [line for line in calls if line.startswith("CONFIG ")][0]
        self.assertTrue(render.startswith("CONFIG DL59=%s BOOT=%s DL06= " % (self.authority_override, self.bootstrap)), render)
        crowded, _calls, _helper = self.run_guard(
            "up -d --wait --pull always mega2", manifest=1, labels=self.root / "labels.yml", dl59=self.override,
        )
        self.assertEqual(crowded.stdout.splitlines()[0], "rc=2")
        self.assertIn("AUTHORITY_CONFLICT: authority compose pin cannot be attached", crowded.stderr)

    def test_dl15_helpers_only_choose_policy_and_override_from_presence(self):
        # Presence alone never claims matching refs: that comparison belongs
        # to the guard. The helpers only answer the wizard's earlier policy
        # and override, and refuse an unpaired pin set or override.
        manifest = self.authority_root / "deployment-manifest.json"
        manifest.write_text(json.dumps({"pinned_images": {"mega2": {"image_ref": "genedna/mega2:1.4.0"}}}), encoding="utf-8")
        script = r'''
source "$1"; export MEGA2_DEPLOY_DIR="$2"; R="$2/secrets/alpha"
flag() { dl_pinned_pull_flag alpha "$1" 2>"$R.err" >/dev/null; echo "flag-$2=$?"; sed -n 1p "$R.err" | sed 's/^/  msg-/'; }
flag always A
dl_pinned_override_for_up alpha >/dev/null 2>&1; echo "ovr-A=$?"
printf 'services: {}\n' >"$R/pinned-images-override.yml"
echo "B=$(dl_pinned_pull_flag alpha always) $(dl_pinned_override_for_up alpha)"
flag missing B
mv "$R/deployment-manifest.json" "$R/saved.json"
echo "C-pull=$(dl_pinned_pull_flag alpha always 2>&1) rc=$?"
dl_pinned_override_for_up alpha >/dev/null 2>&1; echo "ovr-C=$?"
rm -f "$R/pinned-images-override.yml"
echo "D=$(dl_pinned_pull_flag alpha missing) ovr-bytes=$(dl_pinned_override_for_up alpha | wc -c | tr -d ' ')"
'''
        env = self.env()
        ran = subprocess.run(["bash", "-c", script, "dl15-pinned", str(OPS), str(self.deploy)],
                             env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertEqual(ran.stdout.splitlines(), [
            "flag-A=2",
            "  msg-pinned deployment is missing pinned-images-override.yml",
            "ovr-A=2",
            "B=never %s" % self.override,
            "flag-B=0",
            "C-pull=pinned-images-override.yml is present without manifest pins rc=2",
            "ovr-C=2",
            "D=missing ovr-bytes=0",
        ])

    def test_dl15_bundle_carries_the_pinned_guard(self):
        proc = subprocess.run(
            ["bash", "-c", 'source "$1"; :; '
             'declare -F dl15_run_guarded dl15_compose_files dl15_active_image_refs dl15_up_pull_policy >/dev/null && echo functions; '
             'declare -f tui_run | grep -c "dl15_run_guarded \\"\\$op\\" dl15_orig_tui_run"; '
             'declare -f dl15_run_guarded | grep -c "config-refs"',
             "dl15-pinned", str(ROOT / "deploy-local.sh")],
            env=self.env(), capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.splitlines(), ["functions", "1", "1"])


class DeployLocalModuleTests(unittest.TestCase):
    def test_import_deploy_local_from_scripts(self):
        scripts = ROOT / "scripts"
        if str(scripts) not in sys.path:
            sys.path.insert(0, str(scripts))
        import deploy_local
        import deploy_local.py.app as app_mod
        self.assertTrue(callable(app_mod.main))
        self.assertTrue(deploy_local.__path__)


class HubRailTests(unittest.TestCase):
    def _modules(self):
        scripts = ROOT / "scripts"
        if str(scripts) not in sys.path:
            sys.path.insert(0, str(scripts))
        from deploy_local.py import options_schema, tui_hub
        return options_schema, tui_hub

    def test_dl14_overview_provenance_and_sections(self):
        schema, hub = self._modules()
        state = schema.initial_state()
        rows = hub.overview(state)
        self.assertGreaterEqual(len(rows), 50)
        self.assertEqual(len(rows), len(schema.OPTIONS))
        sections = {row["section"] for row in rows}
        self.assertEqual(sections, {item[0] for item in schema.HUB_SECTIONS})
        self.assertEqual(len(schema.HUB_SECTIONS), 8)
        for row in rows:
            self.assertTrue(row["provenance"])
            self.assertEqual(row["provenance"], state["provenance"][row["key"]])
            self.assertIn(row["section_zh"], {item[1] for item in schema.HUB_SECTIONS})
            self.assertIn(row["section_en"], {item[2] for item in schema.HUB_SECTIONS})
            if row["secret"]:
                self.assertEqual(row["value"], "<redacted>")

    def test_dl14_search_reaches_options(self):
        schema, hub = self._modules()
        state = schema.initial_state()
        self.assertGreaterEqual(len(hub.search(state, "")), 50)
        for query in ("端口", "镜像", "飞书", "密码", "port", "feishu", "端口冲突", "数据库密码", "对象存储", "短信", "日志", "gateway port"):
            self.assertGreaterEqual(len(hub.search(state, query)), 1, query)
        feishu = hub.search(state, "飞书")
        self.assertTrue(any(row["key"].startswith("feishu.") or row["key"].startswith("megaui.feishu.") for row in feishu))
        ports = hub.search(state, "端口")
        self.assertGreater(len(ports), 1)
        action = hub.quick_deploy(state)
        self.assertEqual(action["confirmations"], 1)
        self.assertEqual(action["label"], "按当前默认配置快速部署")
        self.assertEqual(action["label_en"], "Deploy now with the current defaults")

    def test_dl14_port_conflict_blocks_save(self):
        schema, hub = self._modules()
        state = schema.initial_state()
        before = state["values"]["ports.mega2_http"]
        blocked = hub.edit_port(state, "ports.mega2_http", 19000, occupied=lambda _port: True)
        self.assertFalse(blocked["saved"])
        self.assertTrue(blocked["conflict"])
        self.assertEqual(state["values"]["ports.mega2_http"], before)
        self.assertEqual(state["provenance"]["ports.mega2_http"], "default")
        saved = hub.edit_port(state, "ports.mega2_http", 19001, occupied=lambda _port: False)
        self.assertTrue(saved["saved"])
        self.assertEqual(state["values"]["ports.mega2_http"], 19001)
        self.assertEqual(state["provenance"]["ports.mega2_http"], "tui")
        colored = hub.render_port(
            {"key": "ports.mega2_http", "port": 19000, "conflict": True},
            columns=80, no_color=False, term="xterm", tty=True,
        )
        self.assertIn("\033[31m", colored)
        plain = hub.render_port(
            {"key": "ports.mega2_http", "port": 19000, "conflict": True},
            columns=40, no_color=False, term="xterm", tty=True,
        )
        self.assertNotIn("\x1b", plain)
        invalid = hub.edit_port(state, "ports.mega2_http", 65536, occupied=lambda _port: False)
        self.assertFalse(invalid["saved"])
        self.assertTrue(invalid.get("invalid"))
        self.assertEqual(state["values"]["ports.mega2_http"], 19001)

    def test_dl14_role_conflict_names_the_other_port(self):
        schema, hub = self._modules()
        state = schema.initial_state()
        before = state["values"]["ports.mega2_http"]
        other = state["values"]["ports.web"]
        self.assertNotEqual(before, other)
        blocked = hub.edit_port(state, "ports.mega2_http", other, occupied=lambda *_args: False)
        self.assertFalse(blocked["saved"])
        self.assertTrue(blocked["conflict"])
        rendered = hub.render_port(blocked, columns=120, no_color=True, term="dumb", tty=False)
        self.assertIn("ports.web", rendered)
        self.assertEqual(state["values"]["ports.mega2_http"], before)
        self.assertEqual(state["provenance"]["ports.mega2_http"], "default")

    def test_dl14_empty_secret_keeps_original_object(self):
        _schema, hub = self._modules()
        existing = "same-object-secret"
        self.assertIs(hub.confirm_secret(existing, ""), existing)
        self.assertIs(hub.confirm_secret(existing, None), existing)
        self.assertEqual(hub.confirm_secret(existing, "replacement-secret"), "replacement-secret")

    def test_dl14_sections_aliases_and_port_candidates(self):
        schema, hub = self._modules()
        self.assertEqual(schema.hub_section("runtime.restart_policy"), "deployment")
        self.assertEqual(schema.hub_section("artifacts.enabled"), "storage")
        self.assertEqual(schema.hub_section("git.push_auth"), "access")
        for key in schema.OPTIONS:
            self.assertIn(schema.hub_section(key), {item[0] for item in schema.HUB_SECTIONS}, key)
        state = schema.initial_state()
        self.assertTrue(any(row["key"].startswith("paths.") for row in hub.search(state, "存储")))
        self.assertTrue(any(row["key"] == "mega2.admin" for row in hub.search(state, "管理员")))
        self.assertTrue(any(row["key"].startswith("megaui.email") for row in hub.search(state, "邮件")))
        changed = hub.edit_port(state, "ports.mega2_http", 19001, occupied=lambda _port: False)
        self.assertTrue(changed["saved"])
        self.assertEqual(state["values"]["ports.mega2_http"], 19001)
        self.assertIn("19001", state["values"]["mega2.public_url"])
        rejected = hub.edit_port(state, "images.mega2", 19002, occupied=lambda _port: False)
        self.assertFalse(rejected["saved"])
        self.assertTrue(rejected["invalid"])
        self.assertNotEqual(state["values"]["images.mega2"], "19002")

    def test_dl14_env_provenance_is_not_hard_coded_default(self):
        schema, hub = self._modules()
        state = schema.load_state(environ={"MEGA2_DATA_DIR": "/x/data", "MEGA2_DEPLOY_LANG": "en"})
        rows = {row["key"]: row for row in hub.overview(state)}
        self.assertEqual(rows["paths.data_dir"]["provenance"], "env")
        self.assertEqual(rows["paths.data_dir"]["value"], "/x/data")
        self.assertEqual(rows["ui.lang"]["provenance"], "env")
        self.assertEqual(rows["ui.lang"]["value"], "en")

    def test_dl14_overview_does_not_print_secret_values(self):
        schema, hub = self._modules()
        state = schema.initial_state()
        state["values"]["secrets.admin_token"] = "wizard-overview-canary"
        screen = hub.render_screen(state, lang="en", columns=80, no_color=True, term="dumb", tty=False)
        self.assertNotIn("wizard-overview-canary", screen)
        self.assertIn("<redacted>", screen)


if __name__ == "__main__":
    unittest.main()
