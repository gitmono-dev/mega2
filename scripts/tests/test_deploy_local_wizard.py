"""Exercise the deployment wizard with a real terminal and Compose renderer, without starting containers."""
import errno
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
RUNNER = """
source "$WIZARD_ROOT/deploy-local.sh"
check_host() { HOST_OS=$WIZARD_OS; }
download_compose_file() { cp "$WIZARD_ROOT/${1##*/}" "$2"; }
load_our_runtime() { OUR_PIDS=" "; OUR_PORTS=" "; }
collect_listeners() { LISTENER_INFO=""; }
run_py() {
  if [[ "$1" == interface-ips ]]; then echo 192.0.2.9
  else python3 -c "$PY_CODE" "$@"; fi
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
  docker_compose config --format json | python3 -c 'import json,sys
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
    pid, fd = pty.fork()
    if pid == 0:
        env = dict(os.environ, TERM=term, NO_COLOR="1", WIZARD_ROOT=str(ROOT),
                   WIZARD_OS="macos" if sys.platform == "darwin" else "linux",
                   WIZARD_EXISTING=str(int(existing)), MEGA2_DEPLOY_DIR=str(work / "state"),
                   MEGA2_DEPLOY_PULL_POLICY="always")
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
            deadline = time.monotonic() + 10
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


@unittest.skipUnless(shutil.which("docker"), "requires Docker Compose CLI")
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
        services = {name: {"volumes": [{"type": "bind", "source": str(data_root / name), "target": target}]}
                    for name, target in (("rustfs", "/data"), ("postgres", "/var/lib/postgresql"),
                                         ("redis", "/data"), ("mega2", "/var/lib/mega2"))}
        saved.write_text(_json.dumps({"services": services}))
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


if __name__ == "__main__":
    unittest.main()
