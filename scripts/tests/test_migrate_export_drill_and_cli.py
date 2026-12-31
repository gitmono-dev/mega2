"""DL-72: passphrase sources, SIGTERM wipe, drill source and closed export gates."""
import io
import json
import os
import shutil
import pty
import signal
import stat
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from pathlib import Path
from unittest import mock

_SCRIPTS = Path(__file__).resolve().parents[1]
_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_SCRIPTS))
from deploy_local.py import app
from deploy_local.py import migrator as mg

SCRIPT = _ROOT / "deploy-local.sh"
SECRET = "hunter2SECRET"
_SAFE_TMP = "/private/tmp" if os.path.isdir("/private/tmp") else os.path.realpath(tempfile.gettempdir())


def setUpModule():
    """No test may resolve, let alone unfreeze, a real deployment of this machine."""
    deploy = tempfile.mkdtemp()
    unittest.addModuleCleanup(shutil.rmtree, deploy, True)
    patcher = mock.patch.dict(os.environ, {"MEGA2_DEPLOY_DIR": deploy})
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


def _cli_env(home):
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "TMPDIR": str(home),
        "MEGA2_DEPLOY_DIR": str(home),
        "PYTHONDONTWRITEBYTECODE": "1",
    }


def run_public(args, home, *, pass_fds=(), stdin=None, env=None, timeout=30):
    return subprocess.run(
        [str(SCRIPT), "--non-interactive", *args],
        cwd=str(_ROOT),
        env=env or _cli_env(home),
        capture_output=True,
        text=True,
        check=False,
        pass_fds=pass_fds,
        stdin=stdin,
        timeout=timeout,
    )


def combined(proc):
    return (proc.stdout or "") + (proc.stderr or "")


def missing_backup(home):
    """A drill source that the open post-127 parser admits; it is never created."""
    return ["--from-backup", str(Path(home) / "absent-backup.tar.gz")]


class D72PassphraseTests(unittest.TestCase):
    def test_dl72_unencrypted_flag_is_removed(self):
        with self.assertRaises(mg.MigrateError) as caught:
            mg.parse_migrate_args(["export", "--intent=drill", "--unencrypted"])
        self.assertEqual(caught.exception.code, "UNENCRYPTED_REMOVED")
        self.assertNotIn(SECRET, caught.exception.message)
        err = io.StringIO()
        code = mg.migrate_cli(["export", "--intent=drill", "--unencrypted"], out=io.StringIO(), err=err)
        self.assertEqual(code, 2)
        self.assertIn("UNENCRYPTED_REMOVED", err.getvalue())
        with tempfile.TemporaryDirectory(dir=_SAFE_TMP) as tmp:
            os.chmod(tmp, 0o700)
            proc = run_public(["migrate", "export", "--intent=drill", "--unencrypted"], tmp)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("UNENCRYPTED_REMOVED", combined(proc))
        self.assertNotIn(SECRET, combined(proc))

    def test_dl72_interactive_passphrase_uses_no_echo_tty_only(self):
        master, slave = pty.openpty()
        slave_name = os.ttyname(slave)
        result = {}
        try:
            child = subprocess.Popen(
                [
                    sys.executable, "-I", "-B", "-W", "error", "-c",
                    (
                        "import sys\n"
                        "sys.path.insert(0, %r)\n"
                        "from deploy_local.py import migrator as mg\n"
                        "secret = mg.read_passphrase_tty(tty_path=%r)\n"
                        "sys.stdout.buffer.write(secret)\n"
                    ) % (str(_SCRIPTS), slave_name),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=_cli_env(_SAFE_TMP),
            )
            deadline = time.time() + 5
            prompt = b""
            while b"passphrase:" not in prompt:
                self.assertLess(time.time(), deadline)
                prompt += os.read(master, 1024)
            self.assertFalse(termios.tcgetattr(slave)[3] & termios.ECHO)
            os.write(master, b"tty-secret\n")
            stdout, stderr = child.communicate(timeout=5)
            self.assertEqual(child.returncode, 0, stderr.decode("utf-8", "replace"))
            result["secret"] = stdout
            os.set_blocking(master, False)
            try:
                echoed = os.read(master, 4096)
            except BlockingIOError:
                echoed = b""
            self.assertNotIn(b"tty-secret", echoed)
            self.assertTrue(termios.tcgetattr(slave)[3] & termios.ECHO)
        finally:
            os.close(master)
            os.close(slave)
        self.assertEqual(result["secret"], b"tty-secret")
        self.assertNotIn(b"tty-secret", prompt)

    def test_dl72_absent_tty_failed_echo_and_signal_registration_are_refused(self):
        with tempfile.TemporaryDirectory(dir=_SAFE_TMP) as tmp:
            os.chmod(tmp, 0o700)
            probe = (
                "import sys\n"
                "sys.path.insert(0, %r)\n"
                "from deploy_local.py import migrator as mg\n"
                "try:\n"
                "    mg.resolve_export_passphrase({})\n"
                "except mg.MigrateError as exc:\n"
                "    sys.stderr.write(exc.code + '\\n')\n"
                "    raise SystemExit(2)\n"
                "sys.stderr.write('ACCEPTED\\n')\n"
                "raise SystemExit(0)\n"
            ) % str(_SCRIPTS)
            proc = subprocess.run(
                [sys.executable, "-I", "-B", "-W", "error", "-c", probe],
                input="fixture\n",
                capture_output=True,
                text=True,
                check=False,
                start_new_session=True,
                env=_cli_env(tmp),
            )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("PASSPHRASE_TTY_REQUIRED", proc.stderr)
        self.assertNotIn("fixture", proc.stdout + proc.stderr)
        self.assertNotIn("ACCEPTED", proc.stderr)
        regular = Path(tempfile.mkdtemp(dir=_SAFE_TMP)) / "not-a-tty"
        try:
            regular.write_text("fixture\n", encoding="utf-8")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.read_passphrase_tty(tty_path=str(regular))
            self.assertEqual(caught.exception.code, "PASSPHRASE_TTY_REQUIRED")
        finally:
            regular.unlink(missing_ok=True)
            regular.parent.rmdir()

        def broken_getpass(prompt):
            raise Warning("echo control failed")

        master, slave = pty.openpty()
        try:
            with self.assertRaises(mg.MigrateError) as caught_echo:
                mg.read_passphrase_tty(getpass_fn=broken_getpass, tty_path=os.ttyname(slave))
            self.assertEqual(caught_echo.exception.code, "PASSPHRASE_TTY_REQUIRED")
            self.assertTrue(termios.tcgetattr(slave)[3] & termios.ECHO)

            class Boom:
                SIGTERM = signal.SIGTERM
                SIGINT = signal.SIGINT
                SIGHUP = signal.SIGHUP

                def getsignal(self, signum):
                    return signal.getsignal(signum)

                def signal(self, signum, handler):
                    raise ValueError("signal registration failed")

            with self.assertRaises(mg.MigrateError) as caught_signal:
                mg.read_passphrase_tty(tty_path=os.ttyname(slave), signal_module=Boom())
            self.assertEqual(caught_signal.exception.code, "PASSPHRASE_TTY_REQUIRED")
            self.assertTrue(termios.tcgetattr(slave)[3] & termios.ECHO)
        finally:
            os.close(master)
            os.close(slave)

    def test_dl72_tty_signal_restores_echo(self):
        master, slave = pty.openpty()
        slave_name = os.ttyname(slave)
        try:
            child = subprocess.Popen(
                [
                    sys.executable, "-I", "-B", "-W", "error", "-c",
                    (
                        "import sys\n"
                        "sys.path.insert(0, %r)\n"
                        "from deploy_local.py import migrator as mg\n"
                        "mg.read_passphrase_tty(tty_path=%r)\n"
                    ) % (str(_SCRIPTS), slave_name),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=_cli_env(_SAFE_TMP),
            )
            deadline = time.time() + 5
            prompt = b""
            while b"passphrase:" not in prompt:
                self.assertLess(time.time(), deadline)
                prompt += os.read(master, 1024)
            self.assertFalse(termios.tcgetattr(slave)[3] & termios.ECHO)
            child.send_signal(signal.SIGTERM)
            child.wait(timeout=5)
            self.assertEqual(child.returncode, 143)
            self.assertTrue(termios.tcgetattr(slave)[3] & termios.ECHO)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)
            if child.stdout is not None:
                child.stdout.close()
            if child.stderr is not None:
                child.stderr.close()
            os.close(master)
            os.close(slave)

    def test_dl72_derived_key_never_reaches_audit_or_logs(self):
        with tempfile.TemporaryDirectory(dir=_SAFE_TMP) as tmp:
            path = Path(tmp) / "pass.txt"
            path.write_text("log-secret\n", encoding="utf-8")
            os.chmod(path, 0o600)
            resolved = mg.resolve_export_passphrase({"passphrase_file": str(path)})
        k_enc, k_mac = mg.derive_master_keys(resolved["passphrase"], bytes(range(16)))
        audit_text = json.dumps(resolved["audit"])
        self.assertNotIn(k_enc.hex(), audit_text)
        self.assertNotIn(k_mac.hex(), audit_text)
        self.assertNotIn("log-secret", audit_text)
        self.assertNotIn("length", resolved["audit"])
        err = io.StringIO()
        code = mg.migrate_cli(["export", "--intent=drill", "--passphrase=" + SECRET], out=io.StringIO(), err=err)
        self.assertEqual(code, 2)
        self.assertNotIn(SECRET, err.getvalue())
        self.assertIn("UNKNOWN_ARGUMENT", err.getvalue())
        with self.assertRaises(mg.MigrateError) as caught:
            mg.assert_child_argv_clean(["openssl", "--passphrase=" + SECRET], SECRET.encode("utf-8"))
        self.assertEqual(caught.exception.code, "PASSPHRASE_IN_CHILD_ARGV")
        self.assertNotIn(SECRET, str(caught.exception))
        with self.assertRaises(mg.MigrateError) as caught_key:
            mg.assert_child_argv_clean(
                ["openssl", "-K", k_enc.hex(), "-macopt", "key:" + k_mac.hex()],
                resolved["passphrase"],
                derived_keys=(k_enc, k_mac),
            )
        self.assertEqual(caught_key.exception.code, "PASSPHRASE_IN_CHILD_ARGV")
        self.assertNotIn(k_enc.hex(), str(caught_key.exception))

    def test_dl72_passphrase_file_permissions_are_enforced(self):
        with tempfile.TemporaryDirectory(dir=_SAFE_TMP) as tmp:
            loose = Path(tmp) / "loose.txt"
            loose.write_text(SECRET + "\n", encoding="utf-8")
            os.chmod(loose, 0o644)
            with self.assertRaises(mg.MigrateError) as caught:
                mg.read_passphrase_file(loose)
            self.assertEqual(caught.exception.code, "PASSPHRASE_FILE_PERMISSIONS")
            public = run_public(
                ["migrate", "export", "--intent=drill", *missing_backup(tmp), "--passphrase-file", str(loose)], tmp,
            )
            self.assertEqual(public.returncode, 2)
            self.assertIn("PASSPHRASE_FILE_PERMISSIONS", combined(public))
            self.assertNotIn(SECRET, combined(public))
            self.assertNotIn("MIGRATE_EXPORT_NOT_YET_ENABLED", combined(public))
            widened = Path(tmp) / "widened.txt"
            widened.write_text("secret\n", encoding="utf-8")
            os.chmod(widened, 0o640)
            with self.assertRaises(mg.MigrateError) as caught_mode:
                mg.read_passphrase_file(widened)
            self.assertEqual(caught_mode.exception.code, "PASSPHRASE_FILE_PERMISSIONS")
            owner_exec = Path(tmp) / "exec.txt"
            owner_exec.write_text("secret\n", encoding="utf-8")
            os.chmod(owner_exec, 0o700)
            with self.assertRaises(mg.MigrateError) as caught_exec:
                mg.read_passphrase_file(owner_exec)
            self.assertEqual(caught_exec.exception.code, "PASSPHRASE_FILE_PERMISSIONS")
            tight = Path(tmp) / "tight.txt"
            tight.write_bytes(b"pass\r\nignored\n")
            os.chmod(tight, 0o600)
            self.assertEqual(mg.read_passphrase_file(tight), b"pass")
            kept = Path(tmp) / "kept.txt"
            kept.write_bytes(b"pa\x0bss\n")
            os.chmod(kept, 0o600)
            self.assertEqual(mg.read_passphrase_file(kept), b"pa\x0bss")
            resolved = mg.resolve_export_passphrase({"passphrase_file": str(tight)})
            self.assertEqual(resolved["source"], "file")
            self.assertEqual(resolved["passphrase"], b"pass")
            accepted = run_public(
                ["migrate", "export", "--intent=drill", *missing_backup(tmp), "--passphrase-file", str(tight)], tmp,
            )
            self.assertEqual(accepted.returncode, 2, combined(accepted))
            self.assertIn("EXPORT_OUTPUT_REQUIRED", combined(accepted))
            self.assertNotIn("PASSPHRASE_", combined(accepted))
            self.assertNotIn("MIGRATE_EXPORT_NOT_YET_ENABLED", combined(accepted))
            self.assertNotIn("pass", combined(accepted))
            self.assertFalse((Path(tmp) / "absent-backup.tar.gz").exists())
            link = Path(tmp) / "link.txt"
            link.symlink_to(tight)
            with self.assertRaises(mg.MigrateError) as caught_link:
                mg.read_passphrase_file(link)
            self.assertEqual(caught_link.exception.code, "PASSPHRASE_FILE_PERMISSIONS")
            linked = run_public(
                ["migrate", "export", "--intent=drill", *missing_backup(tmp), "--passphrase-file", str(link)], tmp,
            )
            self.assertEqual(linked.returncode, 2)
            self.assertIn("PASSPHRASE_FILE_PERMISSIONS", combined(linked))
            directory = Path(tmp) / "dir-secret"
            directory.mkdir()
            with self.assertRaises(mg.MigrateError) as caught_dir:
                mg.read_passphrase_file(directory)
            self.assertEqual(caught_dir.exception.code, "PASSPHRASE_FILE_PERMISSIONS")
            missing = Path(tmp) / "missing.txt"
            with self.assertRaises(mg.MigrateError) as caught_missing:
                mg.read_passphrase_file(missing)
            self.assertEqual(caught_missing.exception.code, "PASSPHRASE_FILE_PERMISSIONS")
            bad = Path(tmp) / "bad.txt"
            bad.write_bytes(b"\xff\xfe\n")
            os.chmod(bad, 0o600)
            with self.assertRaises(mg.MigrateError) as caught_utf:
                mg.read_passphrase_file(bad)
            self.assertEqual(caught_utf.exception.code, "PASSPHRASE_INVALID")

    def test_dl72_passphrase_fd_source_never_touches_argv(self):
        read_fd, write_fd = os.pipe()
        try:
            os.write(write_fd, b"pass\r\nfd-secret\n")
            os.close(write_fd)
            write_fd = None
            resolved = mg.resolve_export_passphrase({"passphrase_fd": read_fd})
        finally:
            if write_fd is not None:
                os.close(write_fd)
            os.close(read_fd)
        self.assertEqual(resolved["source"], "fd")
        self.assertEqual(resolved["passphrase"], b"pass")
        with self.assertRaises(mg.MigrateError) as caught_fd:
            mg.read_passphrase_fd(-1)
        self.assertEqual(caught_fd.exception.code, "PASSPHRASE_FD_INVALID")
        argv = mg.openssl_cipher_argv("encrypt", bytes(range(8)), 7)
        joined = " ".join(argv)
        clean = mg.assert_child_argv_clean(argv, resolved["passphrase"])
        self.assertEqual(clean["passphrase_tokens"], 0)
        self.assertNotIn("--passphrase-fd", joined)
        self.assertNotIn("fd-secret", joined)
        stripped = mg.child_argv_without_passphrase_sources(
            ["export", "--intent=drill", "--passphrase-fd", "7", "--passphrase-file", "/secret/path"]
        )
        self.assertEqual(stripped, ["export", "--intent=drill"])
        with self.assertRaises(mg.MigrateError) as caught:
            mg.assert_child_argv_clean(["openssl", "--passphrase-fd", "3"], b"secret")
        self.assertEqual(caught.exception.code, "PASSPHRASE_IN_CHILD_ARGV")
        with self.assertRaises(mg.MigrateError) as caught_conflict:
            mg.resolve_export_passphrase({"passphrase_file": "/tmp/x", "passphrase_fd": 3})
        self.assertEqual(caught_conflict.exception.code, "PASSPHRASE_SOURCE_CONFLICT")
        with tempfile.TemporaryDirectory(dir=_SAFE_TMP) as tmp:
            os.chmod(tmp, 0o700)
            read_fd, write_fd = os.pipe()
            try:
                os.write(write_fd, SECRET.encode("utf-8") + b"\n")
                os.close(write_fd)
                write_fd = None
                proc = run_public(
                    ["migrate", "export", "--intent=drill", *missing_backup(tmp), "--passphrase-fd", str(read_fd)],
                    tmp,
                    pass_fds=(read_fd,),
                )
            finally:
                if write_fd is not None:
                    os.close(write_fd)
                os.close(read_fd)
            text = combined(proc)
            self.assertEqual(proc.returncode, 2, text)
            self.assertIn("EXPORT_OUTPUT_REQUIRED", text)
            self.assertNotIn("PASSPHRASE_", text)
            self.assertNotIn("MIGRATE_EXPORT_NOT_YET_ENABLED", text)
            self.assertNotIn(SECRET, text)
            self.assertNotIn("--passphrase-fd", text)
            adapter = subprocess.run(
                [
                    "bash", "-c",
                    'source "$1"; dl_ops_module() { printf "%s\\n" "$*"; }; dl_migrate export --intent=drill --passphrase-fd 7 --passphrase-file /secret/path; dl_migrate_export --intent=drill --passphrase-fd=7',
                    "dl72-adapter",
                    str(_ROOT / "scripts" / "deploy_local" / "sh_40_ops.sh"),
                ],
                capture_output=True,
                text=True,
                check=False,
                env=_cli_env(tmp),
            )
            self.assertEqual(adapter.returncode, 0, adapter.stderr)
            self.assertNotIn("--passphrase-fd", adapter.stdout)
            self.assertNotIn("--passphrase-file", adapter.stdout)
            self.assertNotIn("/secret/path", adapter.stdout)
            self.assertIn("migrator export --intent=drill", adapter.stdout)

    def test_dl72_sealed_export_failure_leaves_zero_plaintext_residue(self):
        with tempfile.TemporaryDirectory(dir=_SAFE_TMP) as tmp:
            other = mg.plaintext_staging_dir(tmp, "other-live")
            (other / "keep.txt").write_text("keep", encoding="utf-8")

            def writer(staging):
                (staging / "plaintext.tar").write_bytes(b"torn")
                return b"torn"

            def failing_sealer(plaintext):
                raise RuntimeError("seal failed mid-way")

            with self.assertRaises(RuntimeError):
                mg.run_sealed_export(tmp, tx_id="tx72", plaintext_writer=writer, sealer=failing_sealer)
            self.assertEqual(mg.count_plaintext_residue(tmp, staging=other), 1)
            self.assertTrue((other / "keep.txt").is_file())
            leftovers = [path for path in Path(tmp).iterdir() if path != other]
            self.assertEqual(leftovers, [])

    def test_dl72_sealed_export_success_leaves_zero_plaintext_residue(self):
        with tempfile.TemporaryDirectory(dir=_SAFE_TMP) as tmp:
            observed = {}
            previous = signal.getsignal(signal.SIGTERM)

            def writer(staging):
                observed["mode"] = stat.S_IMODE(os.stat(staging).st_mode)
                observed["handler"] = signal.getsignal(signal.SIGTERM)
                (staging / "plaintext.tar").write_bytes(b"data")
                return b"data"

            result = mg.run_sealed_export(
                tmp, tx_id="tx72-ok", plaintext_writer=writer, sealer=lambda plaintext: plaintext.upper(),
            )
            self.assertEqual(result, b"DATA")
            self.assertEqual(observed["mode"], 0o700)
            self.assertIsNot(observed["handler"], previous)
            self.assertEqual(signal.getsignal(signal.SIGTERM), previous)
            self.assertEqual(mg.count_plaintext_residue(tmp), 0)

    def test_dl72_sigterm_handler_wipes_the_plaintext_staging_area(self):
        with tempfile.TemporaryDirectory(dir=_SAFE_TMP) as tmp:
            other = mg.plaintext_staging_dir(tmp, "other-live")
            (other / "keep.txt").write_text("keep", encoding="utf-8")
            staging = mg.plaintext_staging_dir(tmp, "tx-term")
            (staging / "plaintext.tar").write_bytes(b"secret plaintext")

            class FakeSignalModule:
                SIGTERM = 15

                def __init__(self, fail=False):
                    self.handlers = {self.SIGTERM: "PREVIOUS"}
                    self.fail = fail

                def getsignal(self, signum):
                    return self.handlers.get(signum)

                def signal(self, signum, handler):
                    if self.fail:
                        raise ValueError("signal only works in main thread")
                    previous = self.handlers.get(signum)
                    self.handlers[signum] = handler
                    return previous

            fake_signal = FakeSignalModule()
            handler, previous = mg.install_sigterm_wipe(
                tmp, "tx-term", signal_module=fake_signal, staging=staging,
            )
            self.assertEqual(previous, "PREVIOUS")
            self.assertIn(fake_signal.SIGTERM, fake_signal.handlers)
            with self.assertRaises(SystemExit) as caught:
                handler(fake_signal.SIGTERM, None)
            self.assertEqual(caught.exception.code, 143)
            self.assertEqual(mg.count_plaintext_residue(tmp, staging=staging), 0)
            self.assertTrue((other / "keep.txt").is_file())

            fake_fail = FakeSignalModule(fail=True)
            with self.assertRaises(ValueError):
                mg.run_sealed_export(
                    tmp,
                    tx_id="tx-fail",
                    plaintext_writer=lambda staging: b"x",
                    sealer=lambda plaintext: plaintext,
                    signal_module=fake_fail,
                )
            leftovers = [path.name for path in Path(tmp).iterdir() if path != other]
            self.assertEqual(leftovers, [])
            self.assertTrue((other / "keep.txt").is_file())

            ready = Path(tmp) / "ready"
            child = subprocess.Popen(
                [
                    sys.executable, "-I", "-B", "-c",
                    (
                        "import sys, time\n"
                        "from pathlib import Path\n"
                        "sys.path.insert(0, %r)\n"
                        "from deploy_local.py import migrator as mg\n"
                        "root = %r\n"
                        "def writer(staging):\n"
                        "    Path(root, 'ready').write_text('1', encoding='utf-8')\n"
                        "    time.sleep(30)\n"
                        "    return b'x'\n"
                        "mg.run_sealed_export(root, tx_id='tx-real', plaintext_writer=writer, sealer=lambda p: p)\n"
                    ) % (str(_SCRIPTS), tmp),
                ],
                env=_cli_env(tmp),
            )
            deadline = time.time() + 10
            while time.time() < deadline and not ready.exists():
                time.sleep(0.05)
            self.assertTrue(ready.exists())
            child.send_signal(signal.SIGTERM)
            rc = child.wait(timeout=10)
            self.assertEqual(rc, 143)
            self.assertTrue((other / "keep.txt").is_file())
            residue = [
                path for path in Path(tmp).iterdir()
                if path.name.startswith(mg.PLAINTEXT_STAGING_PREFIX) and path != other
            ]
            self.assertEqual(residue, [])

    def test_dl72_live_copy_without_consistent_source_is_refused(self):
        with self.assertRaises(mg.MigrateError) as caught:
            mg.drill_consistency_source({"intent": "drill"})
        self.assertEqual(caught.exception.code, "DRILL_CONSISTENT_SOURCE_REQUIRED")
        with self.assertRaises(mg.MigrateError) as caught_both:
            mg.drill_consistency_source({"from_backup": "/tmp/x.tar.gz", "quiesce_briefly": True})
        self.assertEqual(caught_both.exception.code, "DRILL_SOURCE_CONFLICT")
        self.assertEqual(mg.drill_consistency_source({"from_backup": "/tmp/x.tar.gz"}), "from_backup")
        self.assertEqual(mg.drill_consistency_source({"quiesce_briefly": True}), "quiesce_briefly")
        with self.assertRaises(mg.MigrateError) as caught_parse:
            mg.parse_migrate_args(["export", "--intent=drill", "--from-backup", "--unencrypted"])
        self.assertEqual(caught_parse.exception.code, "UNENCRYPTED_REMOVED")

    def test_dl72_public_argv_never_contains_passphrase_sources(self):
        with tempfile.TemporaryDirectory(dir=_SAFE_TMP) as tmp:
            root = Path(tmp)
            os.chmod(root, 0o700)
            shim_dir = root / "bin"
            shim_dir.mkdir()
            log = root / "argv.log"
            shim = shim_dir / "python3"
            shim.write_text(
                "#!/bin/sh\n"
                "printf '%s\\n' \"$*\" >> \"$ARGV_LOG\"\n"
                "exec \"$REAL_PYTHON\" \"$@\"\n",
                encoding="utf-8",
            )
            shim.chmod(0o700)
            secret_path = root / "pass.txt"
            secret_path.write_text(SECRET + "\n", encoding="utf-8")
            secret_path.chmod(0o600)
            env = dict(_cli_env(root))
            env["PATH"] = str(shim_dir) + os.pathsep + os.environ.get("PATH", "")
            env["ARGV_LOG"] = str(log)
            env["REAL_PYTHON"] = sys.executable
            read_fd, write_fd = os.pipe()
            try:
                os.write(write_fd, SECRET.encode("utf-8") + b"\n")
                os.close(write_fd)
                write_fd = None
                proc = subprocess.run(
                    [str(SCRIPT), "--non-interactive", "migrate", "export", "--intent=drill", *missing_backup(root),
                     "--passphrase-fd", str(read_fd)],
                    cwd=str(_ROOT), env=env, capture_output=True, text=True, check=False,
                    pass_fds=(read_fd,), timeout=30,
                )
            finally:
                if write_fd is not None:
                    os.close(write_fd)
                os.close(read_fd)
            self.assertEqual(proc.returncode, 2, combined(proc))
            self.assertIn("EXPORT_OUTPUT_REQUIRED", combined(proc))
            self.assertNotIn("MIGRATE_EXPORT_NOT_YET_ENABLED", combined(proc))
            recorded = log.read_text(encoding="utf-8")
            self.assertTrue(recorded)
            self.assertNotIn("--passphrase-fd", recorded)
            self.assertNotIn(SECRET, recorded)
            log.write_text("", encoding="utf-8")
            fd = os.open(str(secret_path), os.O_RDONLY)
            try:
                inline = subprocess.run(
                    [str(SCRIPT), "--non-interactive", "migrate", "export", "--intent=drill", *missing_backup(root),
                     "--passphrase-fd=%d" % fd],
                    cwd=str(_ROOT), env=env, capture_output=True, text=True, check=False,
                    pass_fds=(fd,), timeout=30,
                )
            finally:
                os.close(fd)
            self.assertEqual(inline.returncode, 2, combined(inline))
            self.assertIn("EXPORT_OUTPUT_REQUIRED", combined(inline))
            recorded = log.read_text(encoding="utf-8")
            self.assertTrue(recorded)
            self.assertNotIn("--passphrase-fd", recorded)
            self.assertNotIn(SECRET, recorded)
            log.write_text("", encoding="utf-8")
            by_file = subprocess.run(
                [str(SCRIPT), "--non-interactive", "migrate", "export", "--intent=drill", *missing_backup(root),
                 "--passphrase-file", str(secret_path)],
                cwd=str(_ROOT), env=env, capture_output=True, text=True, check=False, timeout=30,
            )
            self.assertEqual(by_file.returncode, 2, combined(by_file))
            self.assertIn("EXPORT_OUTPUT_REQUIRED", combined(by_file))
            recorded = log.read_text(encoding="utf-8")
            self.assertTrue(recorded)
            self.assertNotIn("--passphrase-file", recorded)
            self.assertNotIn(str(secret_path), recorded)
            self.assertNotIn(SECRET, recorded)
            log.write_text("", encoding="utf-8")
            early = subprocess.run(
                [
                    str(SCRIPT), "--non-interactive", "migrate", "export", "--intent=drill",
                    "--json", "--passphrase-file", str(secret_path),
                ],
                cwd=str(_ROOT), env=env, capture_output=True, text=True, check=False, timeout=30,
            )
            recorded = log.read_text(encoding="utf-8") if log.exists() else ""
            self.assertTrue(recorded)
            self.assertNotIn("--passphrase-file", recorded)
            self.assertNotIn(str(secret_path), recorded)
            self.assertNotIn(SECRET, recorded)
            self.assertNotIn(SECRET, combined(early))
            malformed = subprocess.run(
                [str(SCRIPT), "--non-interactive", "migrate", "export", "--intent=drill", *missing_backup(root),
                 "--passphrase-fd", SECRET],
                cwd=str(_ROOT), env=env, capture_output=True, text=True, check=False, timeout=30,
            )
            self.assertEqual(malformed.returncode, 2)
            self.assertIn("PASSPHRASE_FD_INVALID", combined(malformed))
            self.assertNotIn(SECRET, combined(malformed))
            leaked = subprocess.run(
                [str(SCRIPT), "--non-interactive", "migrate", "export", "--intent=drill", "--passphrase=" + SECRET],
                cwd=str(_ROOT), env=env, capture_output=True, text=True, check=False, timeout=30,
            )
            self.assertEqual(leaked.returncode, 2)
            self.assertNotIn(SECRET, combined(leaked))
            self.assertIn("UNKNOWN_ARGUMENT", combined(leaked))

    def test_dl72_export_gates_are_open_post_127(self):
        err_drill = io.StringIO()
        err_cutover = io.StringIO()
        out = io.StringIO()
        drill_code = mg.migrate_cli(["export", "--intent=drill"], out=out, err=err_drill)
        cutover_code = mg.migrate_cli(["export", "--intent=cutover"], out=out, err=err_cutover)
        self.assertEqual(drill_code, 2)
        self.assertEqual(cutover_code, 2)
        self.assertEqual(json.loads(err_drill.getvalue())["error"]["code"], "DRILL_CONSISTENT_SOURCE_REQUIRED")
        self.assertEqual(json.loads(err_cutover.getvalue())["error"]["code"], "CUTOVER_BUNDLE_REQUIRED")
        self.assertNotIn("NOT_YET_ENABLED", err_drill.getvalue() + err_cutover.getvalue())
        self.assertEqual(out.getvalue(), "")
        with mock.patch.object(mg, "MIGRATE_DRILL_EXPORT_CLI_OPEN", False):
            closed = io.StringIO()
            self.assertEqual(mg.migrate_cli(["export", "--intent=drill"], out=out, err=closed), 2)
            self.assertEqual(json.loads(closed.getvalue())["error"]["code"], "MIGRATE_EXPORT_NOT_YET_ENABLED")
        with mock.patch.object(mg, "MIGRATE_CUTOVER_EXPORT_CLI_OPEN", False):
            closed = io.StringIO()
            self.assertEqual(mg.migrate_cli(["export", "--intent=cutover"], out=out, err=closed), 2)
            self.assertEqual(json.loads(closed.getvalue())["error"]["code"], "MIGRATE_CUTOVER_NOT_YET_ENABLED")
        with tempfile.TemporaryDirectory(dir=_SAFE_TMP) as tmp:
            os.chmod(tmp, 0o700)
            drill = run_public(["migrate", "export", "--intent=drill"], tmp)
            cutover = run_public(["migrate", "export", "--intent=cutover"], tmp)
            self.assertEqual(drill.returncode, 2, combined(drill))
            self.assertEqual(cutover.returncode, 2, combined(cutover))
            self.assertIn("DRILL_CONSISTENT_SOURCE_REQUIRED", combined(drill))
            self.assertIn("CUTOVER_BUNDLE_REQUIRED", combined(cutover))
            self.assertNotIn("MIGRATE_EXPORT_NOT_YET_ENABLED", combined(drill))
            self.assertNotIn("MIGRATE_CUTOVER_NOT_YET_ENABLED", combined(cutover))
            siblings = (
                (["migrate", "import", "--intent=drill"], "DRILL_ARCHIVE_REQUIRED", 2),
                (["migrate", "import", "--intent=cutover"], "CUTOVER_BUNDLE_REQUIRED", 2),
                (["migrate", "drill-cleanup"], '"scanned": 0', 0),
                (["migrate", "prepare-target"], "SOURCE_GRANT_KEY_REQUIRED", 2),
                (["migrate", "revoke-cutover"], "REVOKE_TARGET_REQUIRED", 2),
                (["migrate", "authorize-cutover"], "CUTOVER_GRANT_REQUIRED", 2),
                (["migrate", "unfreeze"], "MIGRATE_DRIVERS_REQUIRED", 2),
                (["migrate", "unfreeze", "--revoke-receipt", "receipt.json"], "REVOKE_RECEIPT_REQUIRED", 2),
                (["restore", "--confirm-destroy"], "RESTORE_ARCHIVE_MISSING", 2),
                (["update", "--check"], "UPDATE_CHECK_READONLY", 0),
                (["update"], "UPDATE_PRECHECK_FAILED", 2),
            )
            for args, code, expected_rc in siblings:
                proc = run_public(args, tmp)
                self.assertEqual(proc.returncode, expected_rc, (args, combined(proc)))
                self.assertIn(code, combined(proc), args)
                self.assertNotIn("NOT_YET_ENABLED", combined(proc), args)
                self.assertNotIn("UNKNOWN_SUBCOMMAND", combined(proc), args)
            unrelated = run_public(["update", "--check", "--passphrase-file", "loose"], tmp)
            self.assertEqual(unrelated.returncode, 2)
            self.assertIn("UNKNOWN_ARGUMENT", combined(unrelated))
            self.assertNotIn("UPDATE_CHECK_READONLY", combined(unrelated))
            status = run_public(["status", "--passphrase-file", "loose"], tmp)
            self.assertNotEqual(status.returncode, 0)
            self.assertNotIn(SECRET, combined(status))
            malformed = (
                ["migrate", "export", "--intent=drill", "--intent=cutover"],
                ["migrate", "export", "--intent=drill", "junk"],
                ["migrate", "export", "--intent=drill", "--wipe", "--confirm-wipe"],
                ["migrate", "export", "--intent=drill", "--passphrase-file"],
            )
            for args in malformed:
                proc = run_public(args, tmp)
                self.assertEqual(proc.returncode, 2, args)
                self.assertNotIn(SECRET, combined(proc))
            err = io.StringIO()
            rc = app.cli_main(
                ["migrate", "export", "--intent=drill"],
                stdout=io.StringIO(),
                stderr=err,
            )
            self.assertEqual(rc, 2)
            self.assertIn("DRILL_CONSISTENT_SOURCE_REQUIRED", err.getvalue())
            self.assertNotIn("MIGRATE_EXPORT_NOT_YET_ENABLED", err.getvalue())
            admitted = ["migrate", "export", "--intent=drill", *missing_backup(tmp)]
            err = io.StringIO()
            rc = app.cli_main(admitted, stdout=io.StringIO(), stderr=err)
            self.assertEqual(rc, 2)
            self.assertIn("EXPORT_OUTPUT_REQUIRED", err.getvalue())
            err = io.StringIO()
            rc = app.cli_main(admitted, unlocked=(), stdout=io.StringIO(), stderr=err)
            self.assertEqual(rc, 78)
            self.assertIn("MIGRATE_EXPORT_NOT_YET_ENABLED", err.getvalue())
            self.assertIn(114, app.DELIVERED_CLOSURES)
            self.assertIn(136, app.DELIVERED_CLOSURES)
            self.assertIn(93, app.DELIVERED_CLOSURES)
            self.assertFalse((Path(tmp) / "absent-backup.tar.gz").exists())

    def test_dl72_parser_rejects_malformed_and_unrelated_flags(self):
        cases = (
            ["export", "--intent=drill", "--intent=cutover"],
            ["export", "--intent=drill", "junk"],
            ["export", "--intent=drill", "--wipe", "--abandon"],
            ["export", "--intent=drill", "--from-backup"],
            ["export", "--intent=drill", "--from-backup", "--output-dir"],
            ["export", "--intent=drill", "--passphrase-file", "--intent=cutover"],
            ["unfreeze", "--wipe", "junk"],
        )
        for argv in cases:
            with self.assertRaises(mg.MigrateError) as caught:
                mg.parse_migrate_args(argv)
            self.assertNotIn(SECRET, caught.exception.message)
            self.assertNotIn("junk", caught.exception.message)
        parsed = mg.parse_migrate_args([
            "export", "--intent=drill", "--from-backup", "/tmp/snap.tar", "--quiesce-briefly",
        ])
        self.assertEqual(parsed["from_backup"], "/tmp/snap.tar")
        self.assertTrue(parsed["quiesce_briefly"])
        source = Path(mg.__file__).read_text(encoding="utf-8")
        self.assertEqual(source.count("def parse_migrate_args("), 1)
        self.assertEqual(source.count('if __name__ == "__main__":'), 1)
        self.assertLess(source.index("def read_passphrase_file("), source.index('if __name__ == "__main__":'))
        self.assertLess(source.index("def run_sealed_export("), source.index('if __name__ == "__main__":'))
        self.assertNotIn("MEGA2_MIGRATE_PASSPHRASE=", Path(_ROOT / "scripts" / "deploy_local" / "sh_00_base.sh").read_text(encoding="utf-8"))
        shell = Path(_ROOT / "scripts" / "deploy_local" / "sh_00_base.sh").read_text(encoding="utf-8")
        self.assertNotIn("cat \"$2\"", shell)
        self.assertNotIn("MEGA2_MIGRATE_PASSPHRASE\"", shell)


if __name__ == "__main__":
    unittest.main()
