"""DL-55 stdout isolation, 10 Hz redraw throttle, and narrow-terminal fallback."""
import fcntl
import json
import os
import pty
import re
import select
import struct
import subprocess
import sys
import tempfile
import termios
import time
import threading
import unittest
from unittest import mock
from io import StringIO
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SCRIPTS))
from deploy_local.py import events, secrets_mgr


class Clock:
    def __init__(self):
        self.now = 10.0

    def __call__(self):
        return self.now

    def advance(self, delta):
        self.now += delta

    def sleep(self, delta):
        self.advance(delta)


def _display_width(text):
    return events.display_width(text)


class TtyThrottleTests(unittest.TestCase):
    def setUp(self):
        secrets_mgr.clear_runtime_secrets()

    def test_dl55_events_stdout_is_ndjson_only(self):
        stdout, stderr = StringIO(), StringIO()
        bus = events.EventBus(events=True, persist=False, stdout=stdout, stderr=stderr, columns=100)
        bus.emit(phase="run", event="start", status="running", message="hello")
        bus.flush_ui()
        records = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["schema_version"], 1)
        self.assertEqual(records[0]["message"], "hello")
        self.assertNotIn("\x1b", stdout.getvalue())
        self.assertFalse(any(line.strip() == "hello" for line in stdout.getvalue().splitlines()))
        self.assertIn("hello", stderr.getvalue())

    def test_dl55_human_logs_go_to_stderr(self):
        stdout, stderr = StringIO(), StringIO()
        bus = events.EventBus(events=True, json_mode=True, persist=False, stdout=stdout, stderr=stderr)
        bus.emit(phase="run", event="start", status="running", message="human-status")
        self.assertEqual(stdout.getvalue().count("\n"), 1)
        self.assertIn("human-status", stderr.getvalue())
        self.assertNotIn("human-status", stdout.getvalue().replace('"message":"human-status"', ""))

    def test_dl55_redraw_rate_at_most_10hz(self):
        clock = Clock()
        throttle = events.RedrawThrottle(clock)
        drawn = []
        for index in range(30):
            drawn.extend(throttle.submit({
                "kind": "progress", "phase": "run", "coalesce": True,
                "terminal": False, "text": str(index),
            }))
        self.assertEqual(len(drawn), 1)
        clock.advance(0.099)
        drawn.extend(throttle.flush())
        self.assertEqual(len(drawn), 1)
        clock.advance(0.002)
        drawn.extend(throttle.flush())
        self.assertEqual(len(drawn), 2)
        self.assertEqual(drawn[-1]["text"], "29")

    def test_dl55_dedupes_only_same_kind_intermediate(self):
        clock = Clock()
        throttle = events.RedrawThrottle(clock)
        first = throttle.submit({
            "kind": "progress", "phase": "run", "coalesce": True, "terminal": False, "text": "a",
        })
        second = throttle.submit({
            "kind": "pull", "phase": "run", "coalesce": True, "terminal": False, "text": "b",
        })
        self.assertEqual([item["text"] for item in first], ["a"])
        self.assertEqual(second, [])
        clock.advance(0.1)
        flushed = throttle.flush()
        self.assertEqual([item["text"] for item in flushed], ["b"])
        terminal = throttle.submit({"kind": "phase", "phase": "run", "terminal": True, "text": "phase"})
        self.assertEqual(terminal, [])
        clock.advance(0.1)
        self.assertEqual([item["text"] for item in throttle.flush()], ["phase"])

    def test_dl55_narrow_terminal_strips_ansi(self):
        colored = "\033[36mprogress\033[0m"
        rendered = events.render_human(colored, columns=40, no_color=False, term="xterm", tty=True)
        self.assertNotIn("\x1b", rendered)
        self.assertIn("progress", rendered)
        colon = "\x1b[38:2::1:2:3mwarn\x1b[0m"
        self.assertEqual(events.strip_ansi(colon), "warn")
        self.assertEqual(events.render_human(colon, columns=40, no_color=False, term="xterm", tty=True), "warn")
        plain = events.render_human(colored, columns=59, no_color=False, term="xterm", tty=True)
        rich = events.render_human(colored, columns=60, no_color=False, term="xterm", tty=True)
        self.assertNotIn("\x1b", plain)
        self.assertIn("\x1b", rich)
        self.assertTrue(events.plain_terminal(59, False, "xterm", True))
        self.assertFalse(events.plain_terminal(60, False, "xterm", True))

    def test_dl55_cjk_wrap_keeps_wide_characters(self):
        self.assertEqual(events.display_width("中"), 2)
        self.assertEqual(events.wrap_text("部署进度中文", 4), ["部署", "进度", "中文"])
        stdout, stderr = StringIO(), StringIO()
        bus = events.EventBus(
            events=True, persist=False, stdout=stdout, stderr=stderr,
            columns=10, no_color=False, term="xterm", tty=True,
        )
        bus.emit(phase="run", event="note", status="ok", message="部署进度中文部署进度")
        bus.close()
        lines = [line for line in stderr.getvalue().splitlines() if line]
        self.assertGreater(len(lines), 1)
        for line in lines:
            self.assertLessEqual(_display_width(line), 10)
        rendered = events.render_human(
            "部署进度中文部署", columns=10, no_color=False, term="xterm", tty=True,
        )
        for line in rendered.splitlines():
            self.assertLessEqual(_display_width(line), 10)
        self.assertEqual(events.wrap_text("中", 1), ["中"])

    def test_dl55_no_color_and_dumb_term(self):
        colored = "\033[31mwarn\033[0m"
        for kwargs in ({"no_color": True, "term": "xterm"}, {"no_color": False, "term": "dumb"}, {"no_color": False, "term": "xterm", "tty": False}):
            rendered = events.render_human(colored, columns=100, tty=kwargs.get("tty", True), no_color=kwargs["no_color"], term=kwargs["term"])
            self.assertNotIn("\x1b", rendered)
            self.assertIn("warn", rendered)

    def test_dl55_stderr_and_log_show_redacted(self):
        secret = "m2-tty-canary-0099"
        stdout, stderr = StringIO(), StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            bus = events.EventBus(
                events=True, persist=True, log_dir=Path(tmp), secrets=[secret],
                stdout=stdout, stderr=stderr, columns=100,
            )
            bus.emit(phase="secrets", event="note", status="ok", message="value " + secret)
            bus.add_secret("canary-12345")
            bus.emit(
                phase="secrets", event="split", status="ok",
                message="canary-\x1b[31m12345\x1b[0m",
            )
            bus.close()
            disk = (Path(tmp) / "deploy-local.log").read_text(encoding="utf-8")
        self.assertNotIn(secret, stdout.getvalue())
        self.assertNotIn(secret, stderr.getvalue())
        self.assertNotIn(secret, disk)
        self.assertNotIn("canary-12345", stderr.getvalue())
        self.assertNotIn("canary-12345", disk)
        self.assertIn("<redacted>", stderr.getvalue())
        self.assertIn("<redacted>", disk)
        self.assertEqual(secrets_mgr.redact_text("canary-\x1b[31m12345\x1b[0m", ["canary-12345"]), "<redacted>")

    def test_dl55_cross_kind_fifo_preserved_and_osc_ansi_stripped(self):
        clock = Clock()
        throttle = events.RedrawThrottle(clock)
        self.assertEqual([f["text"] for f in throttle.submit({"kind": "a", "terminal": False, "text": "1"})], ["1"])
        self.assertEqual(throttle.submit({"kind": "b", "terminal": False, "text": "2"}), [])
        self.assertEqual(throttle.submit({"kind": "c", "terminal": False, "text": "3"}), [])
        clock.advance(0.11)
        self.assertEqual([f["text"] for f in throttle.flush()], ["2"])
        clock.advance(0.11)
        self.assertEqual([f["text"] for f in throttle.submit({"kind": "d", "terminal": False, "text": "4"})], ["3"])
        clock.advance(0.11)
        self.assertEqual([f["text"] for f in throttle.flush()], ["4"])

        osc = "\x1b]8;;https://example.test\x07link\x1b]8;;\x07"
        self.assertEqual(events.render_human(osc, columns=40, no_color=False, term="xterm", tty=True), "link")
        self.assertEqual(events.wrap_text("中", 1), ["中"])

    def test_dl55_progress_burst_is_paced_and_notes_are_kept(self):
        clock = Clock()
        stdout, stderr = StringIO(), StringIO()
        bus = events.EventBus(
            events=True, persist=False, stdout=stdout, stderr=stderr,
            columns=100, clock=clock,
        )
        stamps = []
        original = bus._write_human

        def stamped(text):
            stamps.append((clock(), text))
            return original(text)

        bus._write_human = stamped
        for kind in ("a", "b", "c"):
            bus.progress(phase="run", event=kind, message=kind, current=1, total=2, kind=kind)
        bus.emit(phase="run", event="done", status="final", message="done")
        self.assertEqual(stdout.getvalue().count("\n"), 4)
        self.assertEqual([text for _, text in stamps], ["a"])
        bus.close()
        self.assertEqual(stderr.getvalue(), "a\nb\nc\ndone\n")
        self.assertEqual([text for _, text in stamps], ["a", "b", "c", "done"])
        times = [stamp for stamp, _text in stamps]
        for earlier, later in zip(times, times[1:]):
            self.assertGreaterEqual(later - earlier, 0.1 - 1e-9)

        clock = Clock()
        stdout, stderr = StringIO(), StringIO()
        notes = events.EventBus(
            events=True, persist=False, stdout=stdout, stderr=stderr,
            columns=100, clock=clock,
        )
        for phase, status, message in (
            ("preflight", "ok", "RAM ok"),
            ("preflight", "warn", "disk low: 3 GiB free"),
            ("preflight", "ok", "compose ok"),
        ):
            notes.emit(phase=phase, event="check", status=status, message=message)
        notes.close()
        self.assertEqual(stderr.getvalue().splitlines(), ["RAM ok", "disk low: 3 GiB free", "compose ok"])
        self.assertEqual(stdout.getvalue().count("\n"), 3)

        clock = Clock()
        stdout, stderr = StringIO(), StringIO()
        pending = events.EventBus(
            events=True, persist=False, stdout=stdout, stderr=stderr,
            columns=100, clock=clock,
        )
        pending.emit(phase="run", event="note", status="ok", message="first")
        pending.emit(phase="run", event="note", status="ok", message="second")
        self.assertEqual(stderr.getvalue(), "first\n")
        pending.close()
        self.assertEqual(stderr.getvalue(), "first\nsecond\n")

    def test_dl55_cli_json_narrow_and_no_color_redacted(self):
        secret = "canary-12345"
        script = ROOT / "deploy-local.sh"
        self.assertTrue(script.is_file(), script)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sf = root / "sec"
            sf.write_text(secret, encoding="utf-8")
            os.chmod(sf, 0o600)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            stub = bin_dir / "docker"
            stub.write_text(
                "#!/bin/sh\n"
                "printf 'canary-\\033[31m12345\\033[0m\\n' >&2\n"
                "exit 1\n",
                encoding="utf-8",
            )
            os.chmod(stub, 0o700)
            base_env = {
                "PATH": str(bin_dir) + os.pathsep + "/usr/bin:/bin",
                "HOME": str(root),
                "TMPDIR": str(root),
                "MEGA2_DEPLOY_DIR": str(root / "deploy"),
                "LANG": "C",
                "TERM": "xterm",
            }
            narrow = subprocess.run(
                [str(script), "--non-interactive", "--json",
                 "--secret-file", "test.password={0}".format(sf), "deploy"],
                cwd=str(ROOT),
                env=dict(base_env, COLUMNS="40"),
                capture_output=True, text=True, check=False, timeout=180,
            )
            self.assertNotEqual(narrow.returncode, 0, narrow.stderr)
            narrow_lines = [line for line in narrow.stdout.splitlines() if line.strip()]
            self.assertTrue(narrow_lines)
            for line in narrow_lines:
                self.assertEqual(json.loads(line)["schema_version"], 1)
            self.assertNotIn("\x1b", narrow.stdout + narrow.stderr)
            self.assertNotIn(secret, narrow.stdout + narrow.stderr)
            self.assertIn("<redacted>", narrow.stderr.replace("\n", ""))
            for line in narrow.stderr.splitlines():
                self.assertLessEqual(_display_width(line), 40)

            nocolor = subprocess.run(
                [str(script), "--non-interactive", "--events",
                 "--secret-file", "test.password={0}".format(sf), "deploy"],
                cwd=str(ROOT),
                env=dict(base_env, COLUMNS="100", NO_COLOR="1"),
                capture_output=True, text=True, check=False, timeout=180,
            )
            self.assertNotEqual(nocolor.returncode, 0, nocolor.stderr)
            nocolor_lines = [line for line in nocolor.stdout.splitlines() if line.strip()]
            self.assertTrue(nocolor_lines)
            for line in nocolor_lines:
                self.assertEqual(json.loads(line)["schema_version"], 1)
            self.assertNotIn("\x1b", nocolor.stdout + nocolor.stderr)
            self.assertNotIn(secret, nocolor.stdout + nocolor.stderr)
            self.assertIn("<redacted>", nocolor.stderr)

            master, slave = pty.openpty()
            try:
                fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 10, 0, 0))
                ok_stub = bin_dir / "docker"
                ok_stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                os.chmod(ok_stub, 0o700)
                pty_env = dict(base_env)
                pty_env.pop("COLUMNS", None)
                proc = subprocess.Popen(
                    [str(script), "--non-interactive", "--dry-run", "--events", "deploy"],
                    cwd=str(ROOT), env=pty_env, stdout=subprocess.PIPE, stderr=slave,
                )
                stdout, _ = proc.communicate(timeout=180)
                chunks = []
                os.set_blocking(master, False)
                while True:
                    try:
                        piece = os.read(master, 4096)
                    except BlockingIOError:
                        break
                    except OSError:
                        break
                    if not piece:
                        break
                    chunks.append(piece)
                os.close(slave)
                slave = None
                rendered = b"".join(chunks).decode("utf-8", "replace")
            finally:
                if slave is not None:
                    os.close(slave)
                os.close(master)
            self.assertEqual(proc.returncode, 0, rendered)
            human = [line for line in rendered.replace("\r", "").splitlines() if line.strip()]
            self.assertTrue(human)
            for line in human:
                self.assertLessEqual(_display_width(line), 10)
            self.assertIn("docker", rendered)
            pty_lines = [line for line in stdout.decode("utf-8").splitlines() if line.strip()]
            self.assertTrue(pty_lines)
            for line in pty_lines:
                self.assertEqual(json.loads(line)["schema_version"], 1)

    def test_dl55_shell_spinner_rate_nocolor_and_tail_wrap(self):
        source = SCRIPTS / "deploy_local" / "sh_00_base.sh"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "spinner.out"
            script = root / "spin.sh"
            script.write_text(
                "#!/bin/bash\n"
                "set -euo pipefail\n"
                "trim() { local value=\"$1\"; printf '%s' \"$value\"; }\n"
                "source \"$1\"\n"
                "TUI_FD=1\n"
                "TUI_RICH=1\n"
                "TUI_TICK=0.10\n"
                "TUI_LOG=\"$2\"\n"
                ": >\"$TUI_LOG\"\n"
                "tui_spinner label 0\n",
                encoding="utf-8",
            )
            os.chmod(script, 0o700)
            log = root / "task.log"
            with out.open("wb") as sink:
                proc = subprocess.Popen(
                    ["bash", str(script), str(source), str(log)],
                    stdout=sink, stderr=subprocess.DEVNULL, env=dict(os.environ, TMPDIR=tmp),
                )
                time.sleep(1.05)
                proc.terminate()
                proc.wait(timeout=5)
            blob = out.read_bytes()
            redraws = blob.count(b"\r\033[K")
            self.assertGreaterEqual(redraws, 1)
            self.assertLessEqual(redraws, 11)

            init = root / "init.sh"
            captured = root / "init.out"
            init.write_text(
                "#!/bin/bash\n"
                "set -euo pipefail\n"
                "source \"$1\"\n"
                "exec 4<&0\n"
                "NO_COLOR=1 TERM=xterm tui_init\n"
                "printf 'rich=%s tick=%s\\n' \"$TUI_RICH\" \"$TUI_TICK\"\n"
                "TUI_TASK_LABEL=demo\n"
                "TUI_TASK_START=$SECONDS\n"
                "TUI_LOG=\"$2\"\n"
                "TUI_FD=1\n"
                ": >\"$TUI_LOG\"\n"
                "tui_task_start \"$4\"\n"
                "printf 'END-START\\n'\n"
                "cat \"$3\" >>\"$TUI_LOG\"\n"
                "tui_task_end fail \"$5\"\n",
                encoding="utf-8",
            )
            payload = root / "payload.txt"
            payload.write_text("\033[31m" + ("中" * 19) + "a中\033[0m\n", encoding="utf-8")
            log.write_text("", encoding="utf-8")
            master, slave = pty.openpty()
            try:
                fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 40, 0, 0))
                env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "TERM": "xterm", "NO_COLOR": "1", "COLUMNS": "40", "HOME": str(root)}
                ran = subprocess.run(
                    ["bash", str(init), str(source), str(log), str(payload),
                     "\033[31m" + "界" * 21 + "\033[0m", "\033[34m" + "文" * 21 + "\033[0m"],
                    stdin=slave, stdout=slave, stderr=slave, env=env, check=False, timeout=30,
                )
                chunks = []
                os.set_blocking(master, False)
                while True:
                    try:
                        piece = os.read(master, 4096)
                    except BlockingIOError:
                        break
                    except OSError:
                        break
                    if not piece:
                        break
                    chunks.append(piece)
                os.close(slave)
                slave = None
                text = b"".join(chunks).decode("utf-8", "replace")
            finally:
                if slave is not None:
                    os.close(slave)
                os.close(master)
            self.assertEqual(ran.returncode, 0, text)
            self.assertIn("rich=0", text)
            self.assertIn("tick=0.10", text)
            start, end = text.split("END-START")
            self.assertEqual(start.count("界"), 21)
            self.assertEqual(end.count("界"), 21)
            self.assertEqual(end.count("文"), 21)
            self.assertNotIn("\x1b", text)
            for line in text.splitlines():
                self.assertLessEqual(_display_width(line), 40)
            self.assertNotIn("\033[?25l", text)
            self.assertNotIn("\033[K", text)
            self.assertNotIn("\033[31m", text)
            tail_lines = [line for line in text.replace("\r", "").splitlines() if "中" in line]
            self.assertTrue(tail_lines)
            for line in tail_lines:
                self.assertLessEqual(_display_width(line), 40)
            captured.write_text(text, encoding="utf-8")
            self.assertTrue(captured.is_file())

            wide = root / "wide.sh"
            wide.write_text(
                "#!/bin/bash\n"
                "set -euo pipefail\n"
                "source \"$1\"\n"
                "exec 4<&0\n"
                "tui_init\n"
                "printf 'rich=%s\\n' \"$TUI_RICH\"\n",
                encoding="utf-8",
            )
            os.chmod(wide, 0o700)
            master, slave = pty.openpty()
            try:
                fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 100, 0, 0))
                plain = subprocess.run(
                    ["bash", str(wide), str(source)],
                    stdin=slave, stdout=slave, stderr=slave,
                    env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "TERM": "xterm",
                         "NO_COLOR": "1", "COLUMNS": "100", "HOME": str(root)},
                    check=False, timeout=30,
                )
                chunks = []
                os.set_blocking(master, False)
                while True:
                    try:
                        piece = os.read(master, 4096)
                    except (BlockingIOError, OSError):
                        break
                    if not piece:
                        break
                    chunks.append(piece)
                os.close(slave)
                slave = None
                wide_text = b"".join(chunks).decode("utf-8", "replace")
            finally:
                if slave is not None:
                    os.close(slave)
                os.close(master)
            self.assertEqual(plain.returncode, 0, wide_text)
            self.assertIn("rich=0", wide_text)
            self.assertNotIn("\033[?25l", wide_text)
            master, slave = pty.openpty()
            try:
                fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 100, 0, 0))
                color = subprocess.run(
                    ["bash", str(wide), str(source)],
                    stdin=slave, stdout=slave, stderr=slave,
                    env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "TERM": "xterm",
                         "COLUMNS": "100", "HOME": str(root)},
                    check=False, timeout=30,
                )
                chunks = []
                os.set_blocking(master, False)
                while True:
                    try:
                        piece = os.read(master, 4096)
                    except (BlockingIOError, OSError):
                        break
                    if not piece:
                        break
                    chunks.append(piece)
                os.close(slave)
                slave = None
                color_text = b"".join(chunks).decode("utf-8", "replace")
            finally:
                if slave is not None:
                    os.close(slave)
                os.close(master)
            self.assertEqual(color.returncode, 0, color_text)
            self.assertIn("rich=1", color_text)

    def test_dl55_same_kind_different_phase_is_not_coalesced(self):
        clock = Clock()
        throttle = events.RedrawThrottle(clock)
        first = throttle.submit({"kind": "progress", "phase": "pull", "coalesce": True, "text": "zero"})
        self.assertEqual([frame["text"] for frame in first], ["zero"])
        held = throttle.submit({"kind": "progress", "phase": "pull", "coalesce": True, "text": "one"})
        self.assertEqual(held, [])
        second = throttle.submit({"kind": "progress", "phase": "extract", "coalesce": True, "text": "two"})
        self.assertEqual(second, [])
        clock.advance(0.11)
        self.assertEqual([frame["text"] for frame in throttle.flush()], ["one"])
        clock.advance(0.11)
        self.assertEqual([frame["text"] for frame in throttle.flush()], ["two"])

    def test_dl55_plain_render_strips_nf_c1_and_dcs(self):
        payload = "\x1b[>0c\x1b(B\u90e8\u7f72"
        rendered = events.render_human(payload, columns=40, no_color=False, term="xterm", tty=True)
        self.assertEqual(rendered, "\u90e8\u7f72")
        self.assertNotRegex(rendered, r"\x1b")
        for sample, expected in (
            ("\x1b(B\x1b[mX", "X"),
            ("\x1b%GW", "W"),
            ("\x1b#8V", "V"),
            ("\x9b31mZ", "Z"),
            ("\x1bP1$r0m\x1b\\Y", "Y"),
        ):
            text = events.render_human(sample, columns=40, no_color=False, term="xterm", tty=True)
            self.assertEqual(text, expected)
            self.assertNotIn("\x1b", text)

    def test_dl55_sgr_split_secret_is_redacted_across_chunks(self):
        secret = "canary-12345"
        payload = ("x" * 40) + "canary-\x1b[31m12345\x1b[0m" + ("y" * 80)
        redactor = secrets_mgr.StreamingRedactor([secret])
        out = ""
        for index in range(0, len(payload), 7):
            out += redactor.push(payload[index:index + 7])
        out += redactor.push("", final=True)
        self.assertNotIn(secret, out)
        self.assertNotIn("12345", out)
        self.assertIn("<redacted>", out)

    def test_dl55_short_secret_in_docker_detail_is_redacted(self):
        secret = "demo123"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sf = root / "sec"
            sf.write_text(secret, encoding="utf-8")
            os.chmod(sf, 0o600)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            stub = bin_dir / "docker"
            stub.write_text("#!/bin/sh\nprintf '%s\\n' 'demo123' >&2\nexit 1\n", encoding="utf-8")
            os.chmod(stub, 0o700)
            env = {
                "PATH": str(bin_dir),
                "HOME": str(root),
                "TMPDIR": str(root),
                "MEGA2_DEPLOY_DIR": str(root / "deploy"),
                "COLUMNS": "100",
                "TERM": "xterm",
                "LANG": "C",
            }
            events_py = SCRIPTS / "deploy_local" / "py" / "events.py"
            run = subprocess.run(
                [sys.executable, "-I", "-B", "-W", "error", str(events_py), "cli", "--events",
                 "--secret-file", "megaui.smtp_password={0}".format(sf), "deploy"],
                cwd=SCRIPTS, env=env, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(run.returncode, 0, run.stderr)
            log = root / "deploy" / "secrets" / "mega2" / "deploy-local.log"
            self.assertEqual(run.returncode, 1, run.stderr)
            self.assertEqual(log.stat().st_mode & 0o777, 0o600)
            disk = log.read_text(encoding="utf-8")
            for sink in (run.stdout, run.stderr, disk):
                self.assertIn("<redacted>", sink)
            blob = run.stdout + run.stderr + disk
            self.assertNotIn(secret, blob)
            self.assertIn("<redacted>", blob)
            for line in run.stdout.splitlines():
                if line.strip():
                    self.assertEqual(json.loads(line)["schema_version"], 1)

    def test_dl55_close_releases_log_when_stderr_drain_fails(self):
        clock = Clock()
        stderr = StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            bus = events.EventBus(
                log_dir=Path(tmp), persist=True, events=False, stderr=stderr, clock=clock,
            )
            bus.emit(phase="run", event="note", status="ok", message="first")
            bus.emit(phase="run", event="note", status="ok", message="second")
            stderr.close()
            with self.assertRaises(ValueError):
                bus.close()
            self.assertIsNone(bus._log_fd)

    def test_dl55_two_byte_escapes_and_nested_strips(self):
        for sample in ("A\x1b7B\x1b8C", "\x1bcA", "A\x1b=B", "A\x1b>C", "A\x1b7B"):
            rendered = events.render_human(sample, columns=40, no_color=False, term="xterm", tty=True)
            self.assertNotIn("\x1b", rendered)
        self.assertEqual(events.render_human("A\x1b7B\x1b8C", columns=40, no_color=False, term="xterm", tty=True), "ABC")
        nested = "\x1b" * 4 + "[31mvisible"
        self.assertEqual(events.strip_ansi(nested), "visible")
        self.assertNotIn("\x1b", events.render_human(nested, columns=40, no_color=False, term="xterm", tty=True))
        secret = "canary-12345"
        self.assertEqual(secrets_mgr.redact_text("canary-\x1b712345", [secret]), "<redacted>")
        self.assertEqual(secrets_mgr.redact_text("canary-\x1bc12345", [secret]), "<redacted>")
        kept = events.strip_ansi("daemon says \x1bPq\nERROR: real cause line\nhint")
        self.assertIn("ERROR: real cause line", kept)
        self.assertIn("hint", kept)
        self.assertNotIn("\x1b", kept)

    def test_dl55_tabs_expand_before_wrap(self):
        rendered = events.render_human("A\t中文", columns=10, no_color=True, term="xterm", tty=True)
        self.assertEqual(rendered.splitlines(), ["A       中", "文"])
        for line in rendered.splitlines():
            width = 0
            for ch in line:
                width += 2 if ch in "中文" else 1
            self.assertLessEqual(width, 10)

    def test_dl55_only_progress_may_coalesce(self):
        stdout, stderr = StringIO(), StringIO()
        bus = events.EventBus(events=True, persist=False, clock=Clock(), stdout=stdout, stderr=stderr)
        for text in ("start", "second", "third"):
            bus.emit(phase="run", event="note", status="ok", message=text, coalesce=True)
        for value in range(3):
            bus.progress(phase="run", event="pull", kind="pull", message=str(value), current=value, total=4)
        bus.emit(phase="run", event="pull", status="final", message="finished")
        self.assertEqual([json.loads(line)["seq"] for line in stdout.getvalue().splitlines()], list(range(1, 8)))
        bus.close()
        self.assertEqual(stderr.getvalue().splitlines(), ["start", "second", "third", "2", "finished"])

    def test_dl55_streaming_partial_osc_holds_secret(self):
        redactor = secrets_mgr.StreamingRedactor(["canary-12345"])
        first = redactor.push("canary-\x1b]0;" + "x" * 90)
        self.assertEqual(first, "")
        self.assertEqual(redactor.push("\x07" + "12345", final=True), "<redacted>")

    def test_dl55_progress_coalesces_same_kind(self):
        clock = Clock()
        stdout, stderr = StringIO(), StringIO()
        bus = events.EventBus(
            events=True, persist=False, stdout=stdout, stderr=stderr, columns=100, clock=clock,
        )
        bus.progress(phase="run", event="pull", message="one", current=1, total=3, kind="pull")
        bus.progress(phase="run", event="pull", message="two", current=2, total=3, kind="pull")
        self.assertEqual(stderr.getvalue(), "one\n")
        bus.close()
        self.assertEqual(stderr.getvalue(), "one\ntwo\n")

    def test_dl55_cli_no_color_on_tty_and_shell_threshold(self):
        secret = "canary-nocolor-55"
        script = ROOT / "deploy-local.sh"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sf = root / "sec"
            sf.write_text(secret, encoding="utf-8")
            os.chmod(sf, 0o600)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            stub = bin_dir / "docker"
            stub.write_text("#!/bin/sh\nprintf 'plain-nocolor" + "W" * 150 + "\\n' >&2\nexit 1\n", encoding="utf-8")
            os.chmod(stub, 0o700)
            master, slave = pty.openpty()
            try:
                fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 100, 0, 0))
                env = {
                    "PATH": str(bin_dir) + os.pathsep + "/usr/bin:/bin",
                    "HOME": str(root),
                    "TMPDIR": str(root),
                    "MEGA2_DEPLOY_DIR": str(root / "deploy"),
                    "TERM": "xterm",
                    "NO_COLOR": "1",
                    "COLUMNS": "100",
                    "LANG": "C",
                }
                proc = subprocess.Popen(
                    [str(script), "--non-interactive", "--events",
                     "--secret-file", "test.password={0}".format(sf), "deploy"],
                    cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=slave,
                )
                stdout, _ = proc.communicate(timeout=180)
                chunks = []
                os.set_blocking(master, False)
                while True:
                    try:
                        piece = os.read(master, 4096)
                    except (BlockingIOError, OSError):
                        break
                    if not piece:
                        break
                    chunks.append(piece)
                os.close(slave)
                slave = None
                rendered = b"".join(chunks).decode("utf-8", "replace")
            finally:
                if slave is not None:
                    os.close(slave)
                os.close(master)
            self.assertNotEqual(proc.returncode, 0, rendered)
            self.assertIn("W" * 150, "".join(rendered.splitlines()))
            for line in rendered.splitlines():
                self.assertLessEqual(_display_width(line), 100)
            self.assertNotIn("\x1b", rendered)
            self.assertNotIn(secret, rendered + stdout.decode("utf-8", "replace"))
            self.assertTrue(stdout.decode("utf-8").splitlines())

            source = SCRIPTS / "deploy_local" / "sh_00_base.sh"
            probe = root / "rich.sh"
            probe.write_text(
                "#!/bin/bash\nset -euo pipefail\nsource \"$1\"\nexec 4<&0\n"
                "tui_init\nprintf 'rich=%s\\n' \"$TUI_RICH\"\n",
                encoding="utf-8",
            )
            os.chmod(probe, 0o700)
            master, slave = pty.openpty()
            try:
                fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 59, 0, 0))
                narrow = subprocess.run(
                    ["bash", str(probe), str(source)],
                    stdin=slave, stdout=slave, stderr=slave,
                    env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "TERM": "xterm",
                         "COLUMNS": "59", "HOME": str(root)},
                    check=False, timeout=30,
                )
                chunks = []
                os.set_blocking(master, False)
                while True:
                    try:
                        piece = os.read(master, 4096)
                    except (BlockingIOError, OSError):
                        break
                    if not piece:
                        break
                    chunks.append(piece)
                os.close(slave)
                slave = None
                narrow_text = b"".join(chunks).decode("utf-8", "replace")
            finally:
                if slave is not None:
                    os.close(slave)
                os.close(master)
            self.assertEqual(narrow.returncode, 0, narrow_text)
            self.assertIn("rich=0", narrow_text)

            master, slave = pty.openpty()
            try:
                fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 100, 0, 0))
                dumb = subprocess.run(
                    ["bash", str(probe), str(source)],
                    stdin=slave, stdout=slave, stderr=slave,
                    env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "TERM": "dumb",
                         "COLUMNS": "100", "HOME": str(root)},
                    check=False, timeout=30,
                )
                chunks = []
                os.set_blocking(master, False)
                while True:
                    try:
                        piece = os.read(master, 4096)
                    except (BlockingIOError, OSError):
                        break
                    if not piece:
                        break
                    chunks.append(piece)
                os.close(slave)
                slave = None
                dumb_text = b"".join(chunks).decode("utf-8", "replace")
            finally:
                if slave is not None:
                    os.close(slave)
                os.close(master)
            self.assertEqual(dumb.returncode, 0, dumb_text)
            self.assertIn("rich=0", dumb_text)

    def test_dl55_frozen_clock_uses_real_interval_on_close(self):
        waits = []

        def stalled(delay):
            waits.append(delay)
            self.assertLessEqual(len(waits), 1)

        stderr = StringIO()
        bus = events.EventBus(stderr=stderr, clock=lambda: 10.0, sleep=stalled)
        for text in ("first", "second"):
            bus.emit(phase="run", event="note", status="ok", message=text)
        start = time.monotonic()
        bus.close()
        self.assertGreaterEqual(time.monotonic() - start, 0.098)
        self.assertEqual(stderr.getvalue(), "first\nsecond\n")

    def test_dl55_close_survives_nested_flush(self):
        clock = Clock()
        stdout, stderr = StringIO(), StringIO()
        bus = events.EventBus(
            events=True, persist=False, stdout=stdout, stderr=stderr, columns=100, clock=clock,
        )
        stamps = []
        original = bus._write_human

        def stamped(text):
            stamps.append(clock())
            original(text)

        bus._write_human = stamped
        for message in ("first", "second", "third"):
            bus.emit(phase="run", event="note", status="ok", message=message)

        def nested(delay):
            clock.sleep(delay)
            bus.flush_ui()

        bus.throttle.sleep = nested
        bus.close()
        self.assertEqual(stderr.getvalue(), "first\nsecond\nthird\n")
        self.assertEqual(len(stamps), 3)
        for first, second in zip(stamps, stamps[1:]):
            self.assertGreaterEqual(second - first, 0.1 - 1e-9)

    def test_dl55_concurrent_close_detaches_log_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            bus = events.EventBus(log_dir=tmp)
            fd = bus._log_fd
            entered, resume = threading.Event(), threading.Event()
            calls = []
            real_close = os.close

            def paused_close(handle):
                if handle == fd:
                    calls.append(handle)
                    if len(calls) > 1:
                        return
                    entered.set()
                    resume.wait(5)
                real_close(handle)

            with mock.patch.object(events.os, "close", paused_close):
                thread = threading.Thread(target=bus.close)
                thread.start()
                try:
                    self.assertTrue(entered.wait(3))
                    bus.close()
                finally:
                    resume.set()
                    thread.join(6)
            self.assertFalse(thread.is_alive())
            self.assertEqual(calls, [fd])
            self.assertIsNone(bus._log_fd)

    def test_dl55_slow_stderr_paces_actual_writes(self):
        clock = Clock()

        stamps = []

        class Slow(StringIO):
            def write(self, text):
                if text.strip():
                    if not stamps:
                        clock.advance(0.15)
                    stamps.append(clock())
                return super().write(text)

        stderr = Slow()
        bus = events.EventBus(
            events=True, persist=False, stdout=StringIO(), stderr=stderr, columns=100, clock=clock,
        )
        bus.emit(phase="run", event="note", status="ok", message="first")
        bus.emit(phase="run", event="note", status="ok", message="second")
        bus.close()
        self.assertEqual(stderr.getvalue(), "first\nsecond\n")
        self.assertGreaterEqual(stamps[1] - stamps[0], 0.1 - 1e-9)

    def test_dl55_streaming_holds_escape_split_secret(self):
        secret = "canary-12345"
        payload = "canary-" + ("\x1b[31m" * 20) + "12345"
        redactor = secrets_mgr.StreamingRedactor([secret])
        out = ""
        for index in range(0, len(payload), 7):
            out += redactor.push(payload[index:index + 7])
        out += redactor.push("", final=True)
        self.assertNotIn("canary-", out)
        self.assertNotIn("12345", out)
        self.assertIn("<redacted>", out)

    def test_dl55_shell_adjacent_task_draws(self):
        source = SCRIPTS / "deploy_local" / "sh_00_base.sh"
        script = r'''
source "$1"
exec 3<&0 4>&1
tui_init
printf 'mode=%s tick=%s\n' "$TUI_RICH" "$TUI_TICK"
for task in alpha beta; do
  tui_task_start "$task"
  read -r -t 12 reply
  tui_task_end ok done
done
'''
        for mode in ("normal", "missing", "integer"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                master, slave = pty.openpty()
                try:
                    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 100, 0, 0))
                    env = dict(os.environ, TERM="xterm", NO_COLOR="", COLUMNS="100",
                               TMPDIR=tmp if mode != "missing" else tmp + "/absent")
                    if mode == "integer":
                        shim = Path(tmp) / "sleep"
                        shim.write_text('#!/bin/sh\ncase "$1" in *.*) exit 1;; esac\nexec /bin/sleep "$@"\n')
                        shim.chmod(0o700)
                        env["PATH"] = tmp + os.pathsep + env["PATH"]
                    stamps, data, seen = [], b"", 0
                    marker = re.compile(rb"\x1b\[\?25l|\r\x1b\[K|done")
                    with subprocess.Popen(["bash", "-c", script, "tty", str(source), mode],
                                          env=env, stdin=slave, stdout=slave, stderr=slave) as proc:
                        try:
                            deadline = time.monotonic() + 24
                            while proc.poll() is None or select.select([master], [], [], 0)[0]:
                                self.assertLess(time.monotonic(), deadline, mode)
                                if not select.select([master], [], [], 0.1)[0]:
                                    continue
                                data += os.read(master, 8192)
                                now = time.monotonic()
                                marks = marker.findall(data)
                                for mark in marks[len(stamps):]:
                                    stamps.append(now)
                                    if mark.endswith(b"25l"):
                                        seen = 0
                                    elif mark.endswith(b"[K"):
                                        seen += 1
                                        if seen == 2:
                                            os.write(master, b"\n")
                        finally:
                            if proc.poll() is None:
                                proc.kill()
                    self.assertEqual(proc.returncode, 0, data[:300])
                    self.assertIn(b"mode=1 tick=" + (b"1" if mode == "integer" else b"0.10"), data)
                    self.assertEqual(data.count(b"\x1b[?25h"), 2)
                    self.assertEqual(data.count(b"done"), 2)
                    self.assertGreaterEqual(len(stamps), 10)
                    for a, b in zip(stamps, stamps[1:]):
                        self.assertGreaterEqual(b - a, 0.098, (mode, stamps[:12]))
                    self.assertEqual(list(Path(tmp).glob("dl-tui-pace.*")), [])
                finally:
                    os.close(slave)
                    os.close(master)

    def test_dl55_invalid_columns_measures_terminal(self):
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        with os.fdopen(slave, "w") as stream:
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 43, 0, 0))
            for invalid in ("0", "nope"):
                self.assertEqual(events.detect_columns({"COLUMNS": invalid}, stream, default=77), 43)

    def test_dl55_strips_before_sealing(self):
        bus = events.EventBus(persist=False, stderr=StringIO(), secrets=["canary-12345"])
        with mock.patch.object(bus.redactor, "seal", wraps=bus.redactor.seal) as seal:
            self.assertEqual(bus._clean_text("canary-\x1b[31m12345"), "<redacted>")
            seal.assert_called_once_with("canary-12345")

    def test_dl55_controlled_fields_survive_short_secret_edges(self):
        stdout = StringIO()
        bus = events.EventBus(persist=False, events=True, stdout=stdout, stderr=StringIO(), secrets=["XYz"])
        bus.emit(phase="run", event="note", status="ok", message="value X\033[31mYz")
        bus.close()
        record = json.loads(stdout.getvalue())
        self.assertEqual(record["message"], "value <redacted>")
        self.assertEqual(record["event"], "note")
        self.assertNotIn("XYz", stdout.getvalue())
