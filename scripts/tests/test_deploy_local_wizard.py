"""Exercise the deployment wizard with a real terminal and Compose renderer, without starting containers."""
import errno
import os
from pathlib import Path
import pty
import select
import shutil
import signal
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
    'volume ls') if [[ "$WIZARD_EXISTING" == 1 ]]; then echo test-volume; fi ;;
    'volume inspect') return 1 ;;
    *) echo "Unexpected Docker operation: $*" >&2; return 1 ;;
  esac
}
apply_stack() {
  reset_builder_env
  run_builder "$TMP_DIR/config.json" "$TMP_DIR/test-override.yml" >/dev/null || return 1
  EXTRA_COMPOSE_FILE="$TMP_DIR/test-override.yml"
  docker_compose config --format json | python3 -c 'import json,sys; env=json.load(sys.stdin)["services"]["mega2"]["environment"]; print("OCI=" + env["MEGA_OCI__ENABLED"], "ARTIFACTS=" + env["MEGA_ARTIFACTS__ENABLED"])'
  printf 'APPLY %s %s %s %s %s %s %s %s\\n' "$MODE" "$ACCESS" "$VOLUME_ACTION" "$IMAGE_MEGA2" "$DEPLOY_PULL_POLICY" "${GW_GIT:-}" "$DOMAIN" "$GATEWAY_IMAGE"
}
main "$@"
"""


def run_terminal(work, arg, keys, existing=False, term="dumb", pipe=False, language="zh", preset=False):
    pid, fd = pty.fork()
    if pid == 0:
        env = dict(os.environ, TERM=term, NO_COLOR="1", WIZARD_ROOT=str(ROOT),
                   WIZARD_OS="macos" if sys.platform == "darwin" else "linux",
                   WIZARD_EXISTING=str(int(existing)), MEGA2_DEPLOY_DIR=str(work / "state"),
                   MEGA2_DEPLOY_PULL_POLICY="always")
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


@unittest.skipUnless(shutil.which("docker"), "requires Docker Compose CLI")
class WizardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name)
        self.web = ROOT / f"{PLATFORM}-megaui-compose.yml"
        self.storage = ROOT / f"{PLATFORM}-storage-only-compose.yml"

    def run_ui(self, arg, keys, **opts):
        result = run_terminal(self.work, arg, keys, **opts)
        self.assertFalse((self.work / "state").exists(), "pending choices wrote deployment state")
        return result

    def test_defaults_from_explicit_file(self):
        result = self.run_ui(self.web, [("部署设置", "\n"), ("是否启用 Mega2 OCI Registry", "\n"), ("是否启用 Artifact 存储", "\n"), ("哪些设备可以连接", "\n"), ("应用这些设置", "\n")])
        self.assertIn("APPLY megaui local create genedna/mega2:latest always", result)
        self.assertEqual([result.index(f"{i} / 3") for i in (1, 2, 3)], sorted(result.index(f"{i} / 3") for i in (1, 2, 3)))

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
        self.assertIn("OCI Registry  关闭", result)
        self.assertIn("OCI=false ARTIFACTS=true", result)

    def test_registry_can_enable_from_disabled_compose(self):
        custom = self.work / "disabled.yml"
        custom.write_text(self.web.read_text().replace('${MEGA_OCI__ENABLED:-true}', '"false"'))
        for key, expected in [("\n", "false"), ("1\n", "true")]:
            with self.subTest(expected=expected):
                result = self.run_ui(custom, [("部署设置", "\n"), ("是否启用 Mega2 OCI Registry", key),
                    ("是否启用 Artifact 存储", "\n"), ("哪些设备可以连接", "\n"), ("应用这些设置", "\n")])
                self.assertIn("OCI=" + expected, result)

    def test_artifact_setting_is_independent_and_retained(self):
        for stack in (self.web, self.storage):
            with self.subTest(stack=stack.name):
                result = self.run_ui(stack, [
                    ("部署设置", "\n"), ("是否启用 Mega2 OCI Registry", "1\n"), ("是否启用 Artifact 存储", "2\n"),
                    ("哪些设备可以连接", "\n"), ("应用这些设置", "3\n"), ("部署设置", "\n"),
                    ("是否启用 Mega2 OCI Registry", "\n"), ("是否启用 Artifact 存储", "\n"),
                    ("哪些设备可以连接", "\n"), ("应用这些设置", "\n")])
                self.assertIn("Artifact 存储  关闭（保留已有数据）", result)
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

    def test_cancel_rebuild_by_default(self):
        result = self.run_ui(self.storage, [("部署设置", "\n"), ("是否启用 Mega2 OCI Registry", "\n"), ("是否启用 Artifact 存储", "\n"), ("哪些设备可以连接", "\n"), ("应用这些设置", "\n")], existing=True)
        self.assertIn("数据卷  保留", result)
        self.assertNotIn("APPLY ", result)

    def test_failed_wipe_confirmation_preserves_volumes(self):
        result = self.run_ui(self.storage, [("部署设置", "4\n"), ("清空并重新初始化", "2\n"), ("输入 wipe", "no\n"),
            ("部署设置", "\n"), ("是否启用 Mega2 OCI Registry", "\n"), ("是否启用 Artifact 存储", "\n"), ("哪些设备可以连接", "\n"), ("应用这些设置", "1\n")], existing=True)
        self.assertIn("APPLY storage local keep", result)

    def test_change_stack_then_quit_from_access(self):
        result = self.run_ui(None, [("选择部署内容", "\n"), ("部署设置", "5\n"), ("选择部署内容", "2\n"),
            ("切换部署内容将放弃", "2\n"), ("部署设置", "\n"), ("是否启用 Mega2 OCI Registry", "\n"), ("是否启用 Artifact 存储", "\n"), ("哪些设备可以连接", "q\n")])
        self.assertIn("Git 存储  ·", result)
        self.assertNotIn("APPLY ", result)


if __name__ == "__main__":
    unittest.main()
