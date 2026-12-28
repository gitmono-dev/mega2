"""DL-14 hub PTY protocol: search, one confirm, port color, and no-echo secrets."""
import errno
import json
import os
from pathlib import Path
import pty
import select
import signal
import socket
import subprocess
import sys
import tempfile
import termios
import time
import unittest

SCRIPTS = Path(__file__).resolve().parents[1]
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SCRIPTS))

CHILD = (
    "import os, sys\n"
    "sys.path.insert(0, os.environ['DL_SCRIPTS'])\n"
    "from deploy_local.py.tui_hub import session\n"
    "state = session(sys.stdin, sys.stdout)\n"
    "sys.exit(1 if state.get('_load_error') or state.get('_save_error') or state.get('_deploy_error') else 0)\n"
)

_CLEAR = (
    "MEGA2_DEPLOY_DIR", "HUB_STATE_FILE", "HUB_SECRET_FILE", "HUB_INSTALLER",
    "MEGA2_DATA_DIR", "MEGA2_PROJECT",
)


def isolated_env(tmp, extra=None):
    env = {key: value for key, value in os.environ.items() if key not in _CLEAR and key != "NO_COLOR"}
    home = Path(tmp) / "home"
    state = Path(tmp) / "state"
    home.mkdir(mode=0o700, exist_ok=True)
    state.mkdir(mode=0o700, exist_ok=True)
    env.update({
        "HOME": str(home),
        "TMPDIR": str(tmp),
        "MEGA2_DEPLOY_DIR": str(state),
        "HUB_STATE_FILE": str(state / "deploy-state.json"),
        "MEGA2_DEPLOY_LANG": "zh",
        "LANG": "C.UTF-8",
        "COLUMNS": "80",
        "TERM": "xterm",
    })
    if extra:
        env.update(extra)
    return env


def run_hub(commands, env, timeout=10, expect_success=True):
    pid, fd = pty.fork()
    if pid == 0:
        if "NO_COLOR" not in env:
            os.environ.pop("NO_COLOR", None)
        os.environ.update(env)
        os.environ["DL_SCRIPTS"] = str(SCRIPTS)
        os.execv(sys.executable, [sys.executable, "-I", "-B", "-c", CHILD])
        os._exit(1)
    data = bytearray()
    pos = 0
    exited = False
    status = None
    try:
        for prompt, reply in commands:
            expected = prompt.encode()
            deadline = time.monotonic() + timeout
            while data.find(expected, pos) < 0:
                if time.monotonic() >= deadline:
                    raise AssertionError("timed out at {0!r}\n{1}".format(prompt, data.decode(errors="replace")))
                if not select.select([fd], [], [], 0.2)[0]:
                    continue
                try:
                    chunk = os.read(fd, 8192)
                except OSError as err:
                    if err.errno != errno.EIO:
                        raise
                    chunk = b""
                if not chunk:
                    raise AssertionError("missed {0!r}\n{1}".format(prompt, data.decode(errors="replace")))
                data.extend(chunk)
            pos = data.index(expected, pos) + len(expected)
            os.write(fd, reply.encode() if isinstance(reply, str) else reply)
        deadline = time.monotonic() + timeout
        while not exited:
            if time.monotonic() >= deadline:
                raise AssertionError("child stayed up\n{0}".format(data.decode(errors="replace")))
            waiting, status = os.waitpid(pid, os.WNOHANG)
            if waiting:
                exited = True
            if not select.select([fd], [], [], 0.2)[0]:
                continue
            try:
                chunk = os.read(fd, 8192)
            except OSError as err:
                if err.errno != errno.EIO:
                    raise
                chunk = b""
            if chunk:
                data.extend(chunk)
        output = data.decode().replace("\r", "")
        code = os.waitstatus_to_exitcode(status)
        if expect_success and code != 0:
            raise AssertionError(output)
        return output
    finally:
        if not exited:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        os.close(fd)


def run_hub_process(text, env):
    child_env = dict(env)
    child_env["DL_SCRIPTS"] = str(SCRIPTS)
    return subprocess.run(
        [sys.executable, "-I", "-B", "-c", CHILD], input=text, env=child_env,
        capture_output=True, text=True, check=False, timeout=60,
    )


def _free_port(host="127.0.0.1"):
    """Pick an unused, unoccupied TCP port on host outside schema defaults."""
    from deploy_local.py import options_schema, tui_hub
    initial_values = options_schema.initial_state()["values"]
    reserved = {
        int(initial_values[key])
        for key in (*options_schema.PORT_ROLE_KEYS, "ssh.port")
        if initial_values.get(key) is not None
    }
    initial_text = json.dumps(initial_values)
    for _ in range(64):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind((host, 0))
            port = sock.getsockname()[1]
        finally:
            sock.close()
        if port in reserved or str(port) in initial_text:
            continue
        if not tui_hub.port_occupied(port, host):
            return port
    raise AssertionError("could not allocate a free TCP port on {0}".format(host))


def write_generation(root, password="old-db-secret", rustfs="rustfs-secret-a"):
    from deploy_local.py import secrets_mgr
    root = Path(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    values = {
        secrets_mgr.PG: password,
        secrets_mgr.ACCESS: "rustfs-access-a",
        secrets_mgr.S3: rustfs,
        secrets_mgr.ADMIN: "admin-token-a",
    }
    rendered = secrets_mgr.service_env("storage-only", values)
    files = []
    for service, mapping in rendered.items():
        path = root / (service + ".env")
        body = "".join("{0}={1}\n".format(name, mapping[name]) for name in sorted(mapping))
        path.write_text(body, encoding="utf-8")
        path.chmod(0o600)
        files.append(path.name)
    token = root / "push-token"
    token.write_text("push-token-a", encoding="utf-8")
    token.chmod(0o600)
    files.append("push-token")
    gen = root / secrets_mgr.GENERATION_FILE
    gen.write_text(json.dumps({"complete": True, "files": files}) + "\n", encoding="utf-8")
    gen.chmod(0o600)
    return root


class HubStateAndInputTests(unittest.TestCase):
    def _modules(self):
        from deploy_local.py import options_schema, tui_hub
        return options_schema, tui_hub

    def test_dl14_valid_external_state_is_not_wiped_by_quit(self):
        schema, hub = self._modules()
        with tempfile.TemporaryDirectory() as tmp:
            env = isolated_env(tmp)
            state = schema.initial_state(environ=env)
            schema.apply_value(state, "database.mode", "external", "tui")
            schema.apply_value(state, "deployment.project_name", "prod", "tui")
            schema.apply_value(state, "ports.mega2_http", 19555, "tui")
            path = Path(env["HUB_STATE_FILE"])
            schema.save_state(state, path)
            before = path.read_bytes()
            loaded = hub._load_effective_state(environ=env)
            self.assertNotIn("_load_error", loaded)
            self.assertEqual(loaded["values"]["ports.mega2_http"], 19555)
            self.assertEqual(loaded["_revision"], hub._digest(before))
            run = run_hub_process("quit\n", env)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(path.read_bytes(), before)
            self.assertNotIn("state load failed", run.stdout)

    def test_dl14_load_error_is_reported_and_never_saved(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = isolated_env(tmp)
            path = Path(env["HUB_STATE_FILE"])
            path.write_bytes(b"{not-json")
            before = path.read_bytes()
            run = run_hub_process("quit\n", env)
            self.assertIn("state load failed", run.stdout)
            self.assertEqual(path.read_bytes(), before)
            self.assertNotEqual(run.returncode, 0)
        with tempfile.TemporaryDirectory() as tmp:
            dir_env = isolated_env(tmp, {"HUB_STATE_FILE": str(Path(tmp) / "state")})
            run_dir = run_hub_process("quit\n", dir_env)
            self.assertIn("state load failed", run_dir.stdout)
            self.assertNotEqual(run_dir.returncode, 0)
            self.assertFalse((Path(tmp) / "state" / "deploy-state.json").exists())

    def test_dl14_load_error_refuses_credential_write(self):
        schema, hub = self._modules()
        with tempfile.TemporaryDirectory() as tmp:
            env = isolated_env(tmp)
            path = Path(env["HUB_STATE_FILE"])
            path.write_bytes(b"{not-json")
            loaded = hub._load_effective_state(environ=dict(env, HUB_STATE_FILE=str(path)))
            self.assertIn("_load_error", loaded)
            secrets = Path(env["MEGA2_DEPLOY_DIR"]) / "secrets"
            with self.assertRaises(Exception):
                hub.update_secret(loaded, "database.password", "should-not-write")
            self.assertFalse(secrets.exists())
            run = run_hub_process("secret database.password\nquit\n", env)
            self.assertIn("state load failed", run.stdout)
            self.assertIn("secret failed", run.stdout)
            self.assertFalse(any(Path(env["MEGA2_DEPLOY_DIR"]).rglob("postgres.env")))

    def test_dl14_only_dirty_edits_are_saved(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = isolated_env(tmp)
            path = Path(env["HUB_STATE_FILE"])
            run = run_hub_process("quit\n", env)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertFalse(path.exists())
            port = _free_port()
            edited = run_hub_process("port ports.mega2_http {0}\nquit\n".format(port), env)
            self.assertEqual(edited.returncode, 0, edited.stderr)
            self.assertTrue(path.is_file(), edited.stdout)
            saved_text = path.read_text(encoding="utf-8")
            self.assertIn(str(port), saved_text)
            self.assertEqual(json.loads(saved_text)["values"]["ports.mega2_http"], port)

    def test_dl14_dirty_eof_warns_and_does_not_save(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = isolated_env(tmp)
            path = Path(env["HUB_STATE_FILE"])
            port = _free_port()
            run = run_hub_process("port ports.mega2_http {0}\n".format(port), env)
            self.assertIn("unsaved edits", run.stdout)
            self.assertNotEqual(run.returncode, 0)
            self.assertFalse(path.exists())

    def test_dl14_revision_check_refuses_a_concurrent_writer(self):
        schema, hub = self._modules()
        with tempfile.TemporaryDirectory() as tmp:
            env = isolated_env(tmp)
            state = hub._load_effective_state(environ=env)
            path = Path(state["_state_path"])
            path.write_text('{"schema_version":1,"values":{}}', encoding="utf-8")
            state["_revision"] = "stale"
            state["_dirty"] = True
            self.assertFalse(hub._persist(state, force=True))
            self.assertIn("another writer", state["_save_error"])
            self.assertEqual(path.read_text(encoding="utf-8"), '{"schema_version":1,"values":{}}')

    def test_dl14_invalid_port_key_and_columns_do_not_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = isolated_env(tmp, {"COLUMNS": "abc"})
            run = run_hub_process(
                "port access.domain evil.example\nport feishu.client_secret X\nquit\n", env,
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertIn("invalid", run.stdout)
            self.assertNotIn("Traceback", run.stderr)
            self.assertNotIn("X\n", run.stdout.split("invalid")[0])

    def test_dl14_non_tty_secret_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "secret"
            env = isolated_env(tmp, {"HUB_SECRET_FILE": str(path)})
            run = run_hub_process("secret\nfixture-value\nquit\n", env)
            self.assertIn("secret requires a fresh terminal line", run.stdout)
            self.assertFalse(path.exists())

    def test_dl14_unsupported_secret_is_refused_before_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = isolated_env(tmp)
            run = run_hub_process("secret test.password\nquit\n", env)
            self.assertIn("unsupported credential key", run.stdout)
            self.assertNotIn("secret>", run.stdout)

    def test_dl14_credential_edit_requires_generation_and_keeps_installer_happy(self):
        schema, hub = self._modules()
        with tempfile.TemporaryDirectory() as tmp:
            env = isolated_env(tmp)
            state = schema.initial_state(environ=env)
            state["_project_ready"] = True
            state["_load_error"] = None
            with self.assertRaises(Exception):
                hub.update_secret(state, "secrets.rustfs_secret_key", "new-rustfs-secret")
            root = Path(hub.secrets_mgr.require_derived_secrets_dir(state["values"], fill=False, allow_empty=True))
            self.assertFalse((root / "postgres.env").exists())
            write_generation(root)
            self.assertEqual(hub.update_secret(state, "secrets.rustfs_secret_key", "new-rustfs-secret"), "updated")
            for name in ("rustfs.env", "rustfs-init.env", "mega2.env"):
                text = (root / name).read_text(encoding="utf-8")
                self.assertIn("new-rustfs-secret", text)
            saved = hub.secrets_mgr.saved_values(root)
            self.assertEqual(saved[hub.secrets_mgr.S3], "new-rustfs-secret")
            self.assertEqual(hub.update_secret(state, "database.password", "new-db-secret"), "updated")
            saved = hub.secrets_mgr.saved_values(root)
            self.assertEqual(saved[hub.secrets_mgr.PG], "new-db-secret")
            mega2 = (root / "mega2.env").read_text(encoding="utf-8")
            self.assertIn("new-db-secret", mega2)
            self.assertNotIn("old-db-secret", mega2)
            before = (root / "push-token").read_bytes()
            self.assertEqual(hub.update_secret(state, "secrets.push_token", ""), "kept")
            self.assertEqual((root / "push-token").read_bytes(), before)
            self.assertRaises(ValueError, hub.update_secret, state, "access.domain", "not-a-secret")

    def test_dl14_failed_later_credential_write_rolls_back(self):
        schema, hub = self._modules()
        with tempfile.TemporaryDirectory() as tmp:
            env = isolated_env(tmp)
            state = schema.initial_state(environ=env)
            state["_project_ready"] = True
            root = Path(hub.secrets_mgr.require_derived_secrets_dir(state["values"], fill=False, allow_empty=True))
            write_generation(root)
            before = {path.name: path.read_bytes() for path in root.glob("*.env")}
            original = hub.secrets_mgr.atomic_write
            calls = {"n": 0}

            def flaky(path, text):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise OSError("second write failed")
                return original(path, text)

            hub.secrets_mgr.atomic_write = flaky
            try:
                with self.assertRaises(OSError):
                    hub.update_secret(state, "secrets.rustfs_secret_key", "rolled-back-secret")
            finally:
                hub.secrets_mgr.atomic_write = original
            for name, data in before.items():
                self.assertEqual((root / name).read_bytes(), data)
            hub.secrets_mgr.saved_values(root)

    def test_dl14_overview_redacts_secret_values(self):
        schema, hub = self._modules()
        state = schema.initial_state()
        state["values"]["database.password"] = "overview-canary-secret"
        rows = {row["key"]: row for row in hub.overview(state)}
        self.assertEqual(rows["database.password"]["value"], "<redacted>")
        screen = hub.render_screen(state, lang="zh", columns=80, no_color=True, term="dumb", tty=False)
        self.assertNotIn("overview-canary-secret", screen)
        self.assertIn("<redacted>", screen)

    def test_dl14_search_aliases_include_review_terms(self):
        schema, hub = self._modules()
        state = schema.initial_state()
        for query in ("端口冲突", "数据库密码", "对象存储", "短信", "日志", "gateway port"):
            self.assertGreaterEqual(len(hub.search(state, query)), 1, query)

    def test_dl14_role_conflict_and_bind_address(self):
        schema, hub = self._modules()
        state = schema.initial_state()
        other = state["values"]["ports.web"]
        blocked = hub.edit_port(state, "ports.mega2_http", other, occupied=lambda _port, _host=None: False)
        self.assertFalse(blocked["saved"])
        self.assertTrue(blocked["conflict"])
        self.assertIn("ports.web", blocked.get("message", "") + str(blocked))
        seen = {}

        def probe(port, host="127.0.0.1"):
            seen["host"] = host
            seen["port"] = port
            return False

        schema.apply_value(state, "access.scope", "external", "tui")
        schema.apply_value(state, "access.bind_ip", "0.0.0.0", "tui")
        schema.apply_value(state, "ssh.enabled", True, "tui")
        changed = hub.edit_port(state, "ssh.port", 19022, occupied=probe)
        self.assertTrue(changed["saved"], changed)
        self.assertEqual(seen.get("host"), "0.0.0.0")
        self.assertEqual(seen.get("port"), 19022)
        self.assertEqual(state["values"]["ports.gateway_ssh"], 19022)


class TuiHubPtyTests(unittest.TestCase):
    def test_dl14_pty_search_and_quick_deploy(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "apply.log"
            stub = Path(tmp) / "installer"
            stub.write_text("#!/bin/sh\nprintf apply >> \"$HUB_DEPLOY_LOG\"\nexit 0\n", encoding="utf-8")
            os.chmod(stub, 0o700)
            env = isolated_env(tmp, {"HUB_INSTALLER": str(stub), "HUB_DEPLOY_LOG": str(log)})
            output = run_hub(
                [
                    ("hub> ", "search 端口\n"),
                    ("hub> ", "quick\n"),
                    ("hub> ", "quit\n"),
                ],
                env,
            )
            self.assertTrue(log.is_file(), output)
            self.assertGreaterEqual(log.read_text(encoding="utf-8").count("apply"), 1)
            self.assertFalse((Path(env["HOME"]) / ".mega2" / "deploy-state.json").exists())
        self.assertIn("ports.", output)
        self.assertIn("source=", output)
        self.assertIn("value=", output)
        self.assertIn("按当前默认配置快速部署", output)
        self.assertIn("search <词>", output)
        self.assertNotIn("确认镜像设置？", output)
        self.assertNotIn("Confirm image settings?", output)
        self.assertEqual(output.count("按当前默认配置快速部署"), 2)

    def test_dl14_pty_incremental_search_before_newline(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = run_hub(
                [
                    ("hub> ", "search 端口"),
                    ("hub> search 端口", "\n"),
                    ("hub> ", "quit\n"),
                ],
                isolated_env(tmp),
            )
            self.assertIn("ports.mega2_http", output)
            self.assertIn("search", output)

    def test_dl14_pty_quick_uses_exact_args_and_edited_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            port = _free_port()
            log = Path(tmp) / "calls.log"
            stub = Path(tmp) / "installer"
            stub.write_text(
                "#!/bin/sh\n"
                "printf '%s\\n' \"$*\" >> '{0}'\n"
                "grep -F '{1}' \"$MEGA2_DEPLOY_DIR/deploy-state.json\" >> '{0}' || true\n"
                "exit 0\n".format(log, port),
                encoding="utf-8",
            )
            os.chmod(stub, 0o700)
            env = isolated_env(tmp, {"HUB_INSTALLER": str(stub)})
            output = run_hub(
                [
                    ("hub> ", "port ports.mega2_http {0}\n".format(port)),
                    ("hub> ", "quick\n"),
                    ("hub> ", "quit\n"),
                ],
                env,
            )
            lines = log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(lines.count("--non-interactive --yes"), 1, lines)
            self.assertTrue(any(str(port) in line for line in lines), lines)
            saved_text = Path(env["HUB_STATE_FILE"]).read_text(encoding="utf-8")
            self.assertIn(str(port), saved_text)
            self.assertEqual(json.loads(saved_text)["values"]["ports.mega2_http"], port)
            self.assertIn(str(port), output)

    def test_dl14_pty_installer_failure_is_propagated(self):
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / "installer"
            stub.write_text("#!/bin/sh\nexit 7\n", encoding="utf-8")
            os.chmod(stub, 0o700)
            env = isolated_env(tmp, {"HUB_INSTALLER": str(stub)})
            output = run_hub(
                [("hub> ", "quick\n"), ("hub> ", "quit\n")],
                env,
                expect_success=False,
            )
            self.assertIn("deploy failed: installer exited 7", output)
            script = Path(SCRIPTS) / "deploy_local" / "py" / "tui_hub.py"
            proc = subprocess.run(
                [sys.executable, "-I", "-B", str(script), "hub"], input="quick\nquit\n",
                env=dict(env), capture_output=True, text=True, check=False, timeout=60,
            )
            self.assertEqual(proc.returncode, 1, proc.stderr)

    def test_dl14_real_installer_quick_calls_docker_and_does_not_fake_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            bindir = Path(tmp) / "bin"
            bindir.mkdir()
            log = Path(tmp) / "docker.log"
            docker = bindir / "docker"
            docker.write_text(
                "#!/bin/sh\n"
                "printf '%s\\n' \"$*\" >> '" + str(log) + "'\n"
                "if [ \"$1\" = compose ] && [ \"$2\" = version ]; then echo 'Docker Compose version v5.5.0'; exit 0; fi\n"
                "if [ \"$1\" = version ]; then echo 27.0.0; exit 0; fi\n"
                "if [ \"$1\" = info ]; then exit 0; fi\n"
                "exit 1\n",
                encoding="utf-8",
            )
            docker.chmod(0o755)
            installer = ROOT / "deploy-local.sh"
            env = isolated_env(tmp, {
                "HUB_INSTALLER": str(installer),
                "PATH": str(bindir) + os.pathsep + os.environ.get("PATH", ""),
                "TERM": "dumb",
                "NO_COLOR": "1",
            })
            proc = subprocess.run(
                [sys.executable, "-I", "-B", str(SCRIPTS / "deploy_local" / "py" / "tui_hub.py"), "hub"],
                input="quick\nquit\n", env=env, capture_output=True, text=True, check=False, timeout=180,
            )
            self.assertTrue(log.is_file(), proc.stdout + proc.stderr)
            self.assertGreater(len(log.read_text(encoding="utf-8").splitlines()), 0)
            self.assertNotEqual(proc.returncode, 0, proc.stdout)
            self.assertIn("deploy failed", proc.stdout)

    def test_dl14_pty_typeahead_secret_is_not_accepted_or_echoed(self):
        marker = "canary-typeahead"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "secret"
            output = run_hub(
                [
                    ("hub> ", "secret\n" + marker + "\n"),
                    ("hub> ", "quit\n"),
                ],
                isolated_env(tmp, {"HUB_SECRET_FILE": str(path)}),
            )
            self.assertIn("secret requires a fresh terminal line", output)
            self.assertNotIn(marker, output)
            self.assertFalse(path.exists())

    def test_dl14_pty_port_conflict_color(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        self.addCleanup(sock.close)
        with tempfile.TemporaryDirectory() as tmp:
            output = run_hub(
                [
                    ("hub> ", "port ports.mega2_http {0}\n".format(port)),
                    ("hub> ", "quit\n"),
                ],
                isolated_env(tmp),
            )
        self.assertIn("conflict", output)
        self.assertIn("\x1b[31m", output)
        self.assertIn(str(port), output)

    def test_dl14_pty_secret_no_echo(self):
        password = "m2-hub-echo-canary-77"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "secret"
            original = "original-secret-bytes"
            path.write_text(original, encoding="utf-8")
            kept = run_hub(
                [
                    ("hub> ", "secret\n"),
                    ("secret> ", "\n"),
                    ("hub> ", "quit\n"),
                ],
                isolated_env(tmp, {"HUB_SECRET_FILE": str(path)}),
            )
            self.assertIn("kept", kept)
            self.assertEqual(path.read_text(encoding="utf-8"), original)
            self.assertNotIn(original, kept)
            updated = run_hub(
                [
                    ("hub> ", "secret\n"),
                    ("secret> ", password + "\n"),
                    ("hub> ", "quit\n"),
                ],
                isolated_env(tmp, {"HUB_SECRET_FILE": str(path)}),
            )
            self.assertIn("updated", updated)
            self.assertNotIn(password, updated)
            self.assertEqual(path.read_text(encoding="utf-8"), password)

    def test_dl14_pty_ctrl_c_restores_echo(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = isolated_env(tmp)
            pid, fd = pty.fork()
            if pid == 0:
                os.environ.update(env)
                os.environ["DL_SCRIPTS"] = str(SCRIPTS)
                os.execv(sys.executable, [sys.executable, "-I", "-B", "-c", CHILD])
                os._exit(1)
            data = bytearray()
            original = termios.tcgetattr(fd)
            self.assertTrue(original[3] & termios.ECHO)
            try:
                deadline = time.monotonic() + 10
                while b"hub> " not in data:
                    if time.monotonic() >= deadline:
                        raise AssertionError(data.decode(errors="replace"))
                    if select.select([fd], [], [], 0.2)[0]:
                        data.extend(os.read(fd, 8192))
                os.write(fd, b"\x03")
                deadline = time.monotonic() + 10
                status = None
                while time.monotonic() < deadline:
                    waited, status = os.waitpid(pid, os.WNOHANG)
                    if waited:
                        break
                    if select.select([fd], [], [], 0.2)[0]:
                        try:
                            chunk = os.read(fd, 8192)
                        except OSError:
                            chunk = b""
                        if chunk:
                            data.extend(chunk)
                else:
                    raise AssertionError("hub stayed up after Ctrl-C")
                drain_deadline = time.monotonic() + 2
                while time.monotonic() < drain_deadline:
                    if select.select([fd], [], [], 0.1)[0]:
                        try:
                            chunk = os.read(fd, 8192)
                        except OSError:
                            break
                        if not chunk:
                            break
                        data.extend(chunk)
                    elif b"interrupted" in data:
                        break
                after = termios.tcgetattr(fd)
                self.assertEqual(after[3], original[3])
                self.assertTrue(after[3] & termios.ECHO)
                self.assertIn("interrupted", data.decode(errors="replace"))
            finally:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
                try:
                    os.waitpid(pid, 0)
                except OSError:
                    pass
                os.close(fd)

    def test_dl14_pty_narrow_bilingual(self):
        with tempfile.TemporaryDirectory() as tmp:
            zh = run_hub(
                [("hub> ", "quit\n")],
                isolated_env(tmp, {"COLUMNS": "20", "TERM": "dumb", "NO_COLOR": "1", "MEGA2_DEPLOY_LANG": "zh"}),
            )
            en = run_hub(
                [("hub> ", "quit\n")],
                isolated_env(tmp, {"COLUMNS": "20", "TERM": "dumb", "NO_COLOR": "1", "MEGA2_DEPLOY_LANG": "en"}),
            )
        self.assertNotIn("\x1b", zh)
        self.assertNotIn("\x1b", en)
        zh_flat = zh.replace("\n", "")
        en_flat = en.replace("\n", "")
        self.assertIn("部署", zh_flat)
        self.assertIn("按当前默认配置快速部署", zh_flat)
        self.assertIn("Deployment", en_flat)
        self.assertIn("Deploy now with the current defaults", en_flat)
        self.assertNotIn("确认镜像设置？", zh_flat + en_flat)
        self.assertNotIn("Confirm image settings?", zh_flat + en_flat)
        from deploy_local.py import events
        for line in zh.splitlines():
            if line.strip() and not line.startswith("hub>"):
                self.assertLessEqual(events.display_width(line), 20, line)

    def test_dl14_shell_hub_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = isolated_env(tmp, {"TERM": "dumb", "NO_COLOR": "1"})
            script = ROOT / "deploy-local.sh"
            self.assertTrue(script.is_file(), script)
            run = subprocess.run(
                [str(script), "hub"], input="quit\n", cwd=str(ROOT), env=env,
                capture_output=True, text=True, check=False, timeout=180,
            )
            self.assertEqual(run.returncode, 0, run.stderr + run.stdout)
            self.assertIn("\u6309\u5f53\u524d\u9ed8\u8ba4\u914d\u7f6e\u5feb\u901f\u90e8\u7f72", run.stdout)
            self.assertIn("source=", run.stdout)


if __name__ == "__main__":
    unittest.main()
