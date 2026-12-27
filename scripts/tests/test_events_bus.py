"""DL-11 single-writer NDJSON bus, redaction, and private logs."""
import fcntl
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
from urllib.parse import quote, quote_plus, unquote

SCRIPTS = Path(__file__).resolve().parents[1]
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SCRIPTS))
from deploy_local.py import events, secrets_mgr


class Clock:
    def __init__(self):
        self.now = 50.0

    def __call__(self):
        return self.now


class EventsBusTests(unittest.TestCase):
    def setUp(self):
        secrets_mgr.clear_runtime_secrets()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def bus(self, **kwargs):
        kwargs.setdefault("clock", Clock())
        kwargs.setdefault("persist", False)
        return events.EventBus(**kwargs)

    def _dry_events(self, stdout):
        rows = [json.loads(line) for line in stdout.splitlines()]
        self.assertEqual([(row["seq"], row["event"], row["status"]) for row in rows],
                         [(1, "secret_resolved", "ok"), (2, "docker", "ok"), (3, "dry_run", "skipped")])
        self.assertTrue(all(type(row["seq"]) is int and row["schema_version"] == 1 for row in rows))
        return rows

    def test_dl11_progress_kind_is_opaque_and_preserves_grouping(self):
        kinds = ["progress-canary-one", "progress-canary-two"]
        bus = self.bus(secrets=kinds, stderr=io.StringIO())
        self.addCleanup(bus.close)
        for kind in (kinds[0], kinds[0], kinds[1], kinds[1]):
            bus.progress(phase="compose", event="compose.progress", message=kind,
                         current=1, total=None, kind=kind)
        throttle = bus.throttle
        frames = throttle.rendered + throttle.queue + [throttle.pending]
        self.assertEqual([frame["seq"] for frame in frames], [1, 2, 4])
        for kind in kinds:
            self.assertNotIn(kind, json.dumps(frames))

    def test_dl11_schema_and_monotonic_seq(self):
        bus = self.bus()
        bus.emit(phase="run", event="start", status="running", message="one")
        bus.emit(phase="run", event="finish", status="final", message="two", terminal=True)
        seqs = [record["seq"] for record in bus.records]
        self.assertEqual(seqs, [1, 2])
        for record in bus.records:
            self.assertEqual(record["schema_version"], 1)
            self.assertIs(type(record["seq"]), int)
            self.assertIsInstance(record["elapsed"], float)
            self.assertNotIsInstance(record["elapsed"], bool)
            self.assertTrue(record["total"] is None or type(record["total"]) is int)
            for key in ("ts", "run_id", "phase", "event", "status", "message"):
                self.assertIsInstance(record[key], str)
                self.assertTrue(record[key].strip())
            self.assertEqual(record["run_id"], bus.records[0]["run_id"])

    def test_dl11_total_null_without_content_length(self):
        self.assertIsNone(events.total_from_headers({}))
        self.assertIsNone(events.total_from_headers({"Content-Type": "text/plain"}))
        self.assertEqual(events.total_from_headers({"Content-Length": "12"}), 12)
        bus = self.bus()
        record = bus.progress(phase="compose", event="compose.progress", message="stream",
                              current=4, total=None, kind="compose.progress")
        self.assertIsNone(record["total"])
        self.assertNotIn("percent", record)

    def test_dl11_redacts_before_queue_and_disk(self):
        secret = "m2-evt-canary-" + "abc123xyz"
        log_dir = self.root / "secrets" / "mega2"
        bus = self.bus(log_dir=log_dir, persist=True, secrets=[secret])
        self.addCleanup(bus.close)
        bus.emit(phase="secrets", event="note", status="ok", message="seen " + secret)
        encoded = json.dumps(bus.records)
        disk = bus.log_path.read_text(encoding="utf-8")
        self.assertNotIn(secret, encoded)
        self.assertNotIn(secret, disk)
        self.assertIn("<redacted>", bus.records[0]["message"])
        self.assertIn("<redacted>", disk)

    def test_dl11_generator_protects_every_sink(self):
        secret = "canary-Q7z-418"
        stdout, stderr = io.StringIO(), io.StringIO()
        bus = self.bus(log_dir=self.root / "logs", persist=True, events=True,
                       secrets=(s for s in [secret]), stdout=stdout, stderr=stderr)
        self.addCleanup(bus.close)
        bus.emit(phase="run", event="note", status="ok", message="seen " + secret)
        for text in (json.dumps(bus.records), bus.log_path.read_text(encoding="utf-8"),
                     stdout.getvalue(), stderr.getvalue()):
            self.assertNotIn(secret, text)
            self.assertIn("<redacted>", text)

    def test_dl11_historical_matches_preserve_new_diagnostics(self):
        bus = self.bus(secrets=["Q7z-418"], stderr=io.StringIO())
        for message in ("seen Q7z-418", "connection refused", "seen Q7z%2D418 here", "retry later"):
            bus.emit(phase="run", event="note", status="ok", message=message)
        self.assertEqual([r["message"] for r in bus.records], [
            "seen <redacted>", "connection refused", "seen <redacted> here", "retry later",
        ])
        self.assertTrue(bus.redactor.masks_join("seen Q7z-418 and Q7z%2", "D418 here"))
        self.assertFalse(bus.redactor.masks_join("seen Q7z%2D418", "retry later"))

    def test_dl11_log_modes_0700_0600(self):
        log_dir = self.root / "secrets" / "mega2"
        bus = self.bus(log_dir=log_dir, persist=True)
        self.addCleanup(bus.close)
        bus.emit(phase="run", event="start", status="running", message="hello")
        self.assertEqual(stat.S_IMODE(log_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(bus.log_path.stat().st_mode), 0o600)
        self.assertGreater(bus.log_path.stat().st_size, 0)

    def test_dl11_cross_chunk_and_percent_encoding(self):
        secret = "p@ss/word?canary"
        redactor = secrets_mgr.StreamingRedactor([secret])
        prefix = "A" * 400
        emitted = redactor.push(prefix)
        self.assertIn("A", emitted)
        self.assertNotIn(secret, emitted)
        parts = [secret[:4], secret[4:8], "\r", secret[8:]]
        body = ""
        for part in parts:
            body += redactor.push(part)
        body += redactor.push(" tail", final=True)
        self.assertNotIn(secret, body)
        self.assertIn("<redacted>", body)
        encoded = quote(secret, safe="")
        encoded_redactor = secrets_mgr.StreamingRedactor([secret])
        encoded_out = ""
        step = 5
        for index in range(0, len(encoded), step):
            encoded_out += encoded_redactor.push(encoded[index:index + step])
        encoded_out += encoded_redactor.push(" done", final=True)
        self.assertNotIn(secret, encoded_out)
        self.assertNotIn(encoded, encoded_out)
        self.assertIn("<redacted>", encoded_out)

    def test_dl11_secret_resolved_and_docker_unreachable(self):
        secret = "m2-evt-canary-docker-001"
        secret_path = self.root / "secret"
        secret_path.write_text(secret, encoding="utf-8")
        os.chmod(secret_path, 0o600)
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        log_path = self.root / "docker.log"
        stub = bin_dir / "docker"
        stub.write_text(
            "#!/bin/sh\n"
            "printf '%s\\n' \"$*\" >> \"$DOCKER_STUB_LOG\"\n"
            "if [ -n \"$DOCKER_HOST\" ]; then echo 'Cannot connect to the Docker daemon' >&2; exit 1; fi\n"
            "echo '{\"Server\":{\"ApiVersion\":\"1.45\"}}'\n",
            encoding="utf-8",
        )
        os.chmod(stub, 0o700)
        scripts = SCRIPTS
        home = self.root / "home"
        home.mkdir()
        deploy = self.root / "deploy"
        deploy.mkdir()
        base_env = {
            "PATH": str(bin_dir),
            "HOME": str(home),
            "TMPDIR": str(self.root),
            "DOCKER_STUB_LOG": str(log_path),
            "MEGA2_DEPLOY_DIR": str(deploy),
            "LANG": "C",
        }
        events_py = scripts / "deploy_local" / "py" / "events.py"
        dry = subprocess.run(
            [sys.executable, "-I", "-B", str(events_py), "cli",
             "--non-interactive", "--dry-run", "--events",
             "--secret-file", "test.password={0}".format(secret_path),
             "deploy", "--mode=storage-only"],
            cwd=scripts, env=base_env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self._dry_events(dry.stdout)
        self.assertNotIn(secret, dry.stdout + dry.stderr)
        self.assertFalse(any(deploy.rglob("*")))
        fault_deploy = self.root / "fault"
        fault_deploy.mkdir()
        fault_env = dict(base_env, MEGA2_DEPLOY_DIR=str(fault_deploy), DOCKER_HOST="unix://missing")
        log_path.write_text("", encoding="utf-8")
        fault = subprocess.run(
            [sys.executable, "-I", "-B", str(events_py), "cli",
             "--non-interactive", "--mode=storage-only",
             "--secret-file", "test.password={0}".format(secret_path)],
            cwd=scripts, env=fault_env, capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(fault.returncode, 0)
        self.assertTrue(log_path.read_text(encoding="utf-8").strip())
        project = fault_deploy / "secrets" / "mega2"
        self.assertTrue(project.is_dir())
        self.assertEqual(stat.S_IMODE(project.stat().st_mode), 0o700)
        logs = [path for path in project.rglob("*.log") if path.is_file() and path.stat().st_size > 0]
        self.assertGreaterEqual(len(logs), 1)
        self.assertTrue(all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in logs))
        blob = "\n".join([fault.stdout, fault.stderr] + [path.read_text(encoding="utf-8") for path in logs])
        records = []
        for line in blob.splitlines():
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                records.append(json.loads(line))
        self.assertTrue(any(item.get("stage") == "preflight" and item.get("code") == "DOCKER_UNREACHABLE" for item in records))
        self.assertTrue(any(
            item.get("event") == "secret_resolved" and item.get("key") == "test.password"
            and item.get("provenance") == "secret-file" and item.get("value") == "<redacted>"
            for item in records
        ))
        self.assertNotIn(secret, blob)

    def test_dl11_ensure_project_secrets_hides_explicit_token(self):
        token = "m2-evt-canary-explicit-01"
        project = self.root / "secrets" / "mega2"
        project.mkdir(parents=True)
        os.chmod(project, 0o700)
        secrets_mgr.ensure_project_secrets(project, mode="storage-only", explicit_secrets={"test.password": token})
        self.assertEqual(stat.S_IMODE(project.stat().st_mode), 0o700)
        files = [path for path in project.rglob("*") if path.is_file()]
        self.assertGreaterEqual(len(files), 1)
        self.assertTrue(all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in files))
        disk = "\n".join(path.read_text(encoding="utf-8", errors="ignore") for path in files)
        self.assertNotIn(token, disk)
        secrets_mgr.register_runtime_secret(token)
        self.assertNotIn(token, secrets_mgr.redact_text("token " + token))
        self.assertIn("<redacted>", secrets_mgr.redact_text("token " + token))

    def test_dl11_shell_entry_owns_events_flags_only(self):
        secret = "m2-evt-shell-canary-001"
        secret_path = self.root / "secret"
        secret_path.write_text(secret, encoding="utf-8")
        os.chmod(secret_path, 0o600)
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        stub = bin_dir / "docker"
        stub.write_text(
            "#!/bin/sh\n"
            "printf '%s\\n' \"$*\" >> \"$DOCKER_STUB_LOG\"\n"
            "echo '{\"Server\":{\"ApiVersion\":\"1.45\"}}'\n",
            encoding="utf-8",
        )
        os.chmod(stub, 0o700)
        home = self.root / "home"
        home.mkdir()
        deploy = self.root / "deploy"
        deploy.mkdir()
        env = {
            "PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
            "HOME": str(home),
            "TMPDIR": str(self.root),
            "DOCKER_STUB_LOG": str(self.root / "docker.log"),
            "MEGA2_DEPLOY_DIR": str(deploy),
            "LANG": "C",
        }
        script = ROOT / "deploy-local.sh"
        self.assertTrue(script.is_file(), script)
        run = subprocess.run(
            [str(script), "--non-interactive", "--dry-run", "--events",
             "--secret-file", "test.password={0}".format(secret_path),
             "deploy", "--mode=storage-only"],
            cwd=str(ROOT), env=env, capture_output=True, text=True, check=False, timeout=180,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        self._dry_events(run.stdout)
        with self.assertRaises(json.JSONDecodeError):
            self._dry_events("human banner\n" + run.stdout)
        self.assertNotIn(secret, run.stdout + run.stderr)
        self.assertFalse(any(deploy.rglob("*")))
        plain = subprocess.run(
            [str(script), "--non-interactive", "--dry-run"],
            cwd=str(ROOT), env=env, capture_output=True, text=True, check=False, timeout=180,
        )
        self.assertEqual([], [line for line in plain.stdout.splitlines()
                              if line.startswith('{"schema_version":1')], plain.stdout)

    def test_dl11_stream_redacts_key_value_and_url_creds_across_chunks(self):
        secret = "s3cret!canary#99"
        redactor = secrets_mgr.StreamingRedactor([secret])
        chunks = [
            "prefix pass",
            "word=val_across_cut ",
            "https://user:",
            "inline_pw@example.test/repo ",
            "tail",
        ]
        out = "".join(redactor.push(c) for c in chunks) + redactor.push("", final=True)
        self.assertNotIn("val_across_cut", out)
        self.assertNotIn("inline_pw", out)
        self.assertIn("<redacted>", out)

        bus = self.bus(secrets=[secret])
        self.assertEqual(bus.redact("abc", final=False), "")
        bus.emit(phase="run", event="note", status="ok", message="msg " + secret)
        self.assertNotIn("abc", bus.records[0]["message"])
        self.assertIn("<redacted>", bus.records[0]["message"])
        self.assertEqual(bus.redact("", final=True), "abc")

    def test_dl11_url_before_userinfo_colon_stays_bounded(self):
        for length in (20, 6000):
            authority = "https://" + "u" * length
            redactor = secrets_mgr.StreamingRedactor([])
            out = redactor.push(authority)
            self.assertLessEqual(len(redactor.buf), redactor._buffer_cap())
            out += redactor.push(":inline_pw@example.test/path", final=True)
            self.assertNotIn("inline_pw", out)
            self.assertIn("<redacted>", out)
            self.assertIn("@example.test/path", out)
        plain = "http://long-hostname.example.test/path:public"
        redactor = secrets_mgr.StreamingRedactor([])
        self.assertEqual("".join(redactor.push(c) for c in plain) + redactor.push("", final=True), plain)

    def test_dl11_invalid_content_length_returns_null(self):
        self.assertIsNone(events.total_from_headers({"Content-Length": "not-a-num"}))
        self.assertIsNone(events.total_from_headers({"Content-Length": "-5"}))
        self.assertIsNone(events.total_from_headers({"Content-Length": "1_0"}))
        self.assertEqual(events.total_from_headers({"content-length": " 42 "}), 42)

    def test_dl11_rejects_path_traversal_project(self):
        events_py = SCRIPTS / "deploy_local" / "py" / "events.py"
        deploy = self.root / "deploy"
        deploy.mkdir()
        env = {"MEGA2_DEPLOY_DIR": str(deploy), "HOME": str(self.root), "TMPDIR": str(self.root), "PATH": "/usr/bin:/bin"}
        res = subprocess.run(
            [sys.executable, "-I", "-B", str(events_py), "cli", "--events", "--dry-run", "--project", "../evil"],
            cwd=SCRIPTS, env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(res.returncode, 2)
        self.assertIn("UNKNOWN_ARGUMENT", res.stderr)
        self.assertFalse((deploy / "secrets").exists())

    def test_dl11_nested_and_split_messages_do_not_rebuild_secrets(self):
        secret = "abcdefgh"
        bus = self.bus(secrets=[secret], events=True)
        bus.emit(phase="run", event="note", status="ok", message="abcd")
        bus.emit(phase="run", event="note", status="ok", message="efgh")
        joined = bus.records[0]["message"] + bus.records[1]["message"]
        self.assertNotIn(secret, joined)
        self.assertNotIn(secret, json.dumps(bus.records))
        bus.emit(phase="run", event="note", status="ok", message="ok",
                 detail={"items": [secret]})
        self.assertNotIn(secret, json.dumps(bus.records[-1]))
        self.assertIn("<redacted>", json.dumps(bus.records[-1]["detail"]))

    def test_dl11_short_secret_and_utf8_percent_encoding(self):
        short = "abc123"
        redactor = secrets_mgr.StreamingRedactor([short])
        self.assertNotIn(short, redactor.push(short, final=True))
        secret = "caf\u00e9-1234"
        encoded = quote(secret, safe="")
        encoded_redactor = secrets_mgr.StreamingRedactor([secret])
        out = ""
        for index in range(0, len(encoded), 3):
            out += encoded_redactor.push(encoded[index:index + 3])
        out += encoded_redactor.push("", final=True)
        self.assertNotIn(secret, out)
        self.assertNotIn(encoded, out)
        self.assertIn("<redacted>", out)

    def test_dl11_failed_emit_keeps_seq_run_id_and_rejects_nan(self):
        bus = self.bus()
        first = bus.emit(phase="run", event="note", status="ok", message="ok")
        with self.assertRaises(TypeError):
            bus.emit(phase="run", event="note", status="ok", message="ok", detail=object())
        self.assertEqual(bus.seq, 1)
        third = bus.emit(phase="run", event="note", status="ok", message="ok", run_id="other")
        self.assertEqual(third["run_id"], first["run_id"])
        self.assertEqual(third["seq"], 2)
        with self.assertRaises(TypeError):
            bus.emit(phase="run", event="note", status="ok", message="ok", elapsed=float("nan"))
        self.assertEqual(bus.seq, 2)

    def test_dl11_shell_fault_duplicate_mode_and_print_config(self):
        secret = "m2-evt-shell-fault-001"
        secret_path = self.root / "secret"
        secret_path.write_text(secret, encoding="utf-8")
        os.chmod(secret_path, 0o600)
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        docker_log = self.root / "docker.log"
        stub = bin_dir / "docker"
        stub.write_text(
            "#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$DOCKER_STUB_LOG\"\n"
            "echo 'Cannot connect to the Docker daemon' >&2\nexit 1\n",
            encoding="utf-8",
        )
        os.chmod(stub, 0o700)
        home = self.root / "home"
        home.mkdir()
        deploy = self.root / "deploy"
        deploy.mkdir()
        env = {
            "PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
            "HOME": str(home),
            "TMPDIR": str(self.root),
            "DOCKER_STUB_LOG": str(docker_log),
            "MEGA2_DEPLOY_DIR": str(deploy),
            "LANG": "C",
        }
        script = ROOT / "deploy-local.sh"
        fault = subprocess.run(
            [str(script), "--non-interactive", "--mode=storage-only",
             "--secret-file", "test.password={0}".format(secret_path)],
            cwd=str(ROOT), env=env, capture_output=True, text=True, check=False, timeout=180,
        )
        self.assertNotEqual(fault.returncode, 0, fault.stderr)
        self.assertTrue(docker_log.read_text(encoding="utf-8").strip())
        project = deploy / "secrets" / "mega2"
        self.assertEqual(stat.S_IMODE(project.stat().st_mode), 0o700)
        logs = list(project.glob("*.log"))
        self.assertGreaterEqual(len(logs), 1)
        self.assertEqual(stat.S_IMODE(logs[0].stat().st_mode), 0o600)
        blob = fault.stdout + fault.stderr + logs[0].read_text(encoding="utf-8")
        self.assertIn("DOCKER_UNREACHABLE", blob)
        self.assertIn("secret_resolved", blob)
        self.assertNotIn(secret, blob)
        dup_deploy = self.root / "dup"
        dup_deploy.mkdir()
        dup_env = dict(env, MEGA2_DEPLOY_DIR=str(dup_deploy), DOCKER_STUB_LOG=str(self.root / "dup-docker.log"))
        dup = subprocess.run(
            [str(script), "--events", "--dry-run", "--mode=storage-only", "--mode=storage-only"],
            cwd=str(ROOT), env=dup_env, capture_output=True, text=True, check=False, timeout=180,
        )
        self.assertEqual(dup.returncode, 2, dup.stderr)
        self.assertFalse((dup_deploy / "secrets").exists())
        cfg_log = self.root / "cfg-docker.log"
        cfg_env = dict(env, DOCKER_STUB_LOG=str(cfg_log), MEGA2_DEPLOY_DIR=str(self.root / "cfg"))
        (self.root / "cfg").mkdir()
        cfg = subprocess.run(
            [str(script), "--events", "--print-config"],
            cwd=str(ROOT), env=cfg_env, capture_output=True, text=True, check=False, timeout=180,
        )
        self.assertFalse(cfg_log.exists() and cfg_log.read_text(encoding="utf-8").strip())
        self.assertFalse(any((self.root / "cfg").rglob("*.log")))
        self.assertNotIn("DOCKER_UNREACHABLE", cfg.stdout + cfg.stderr)

    def test_dl11_split_points_and_layered_percent_encoding_do_not_leak(self):
        secret = "abcdefgh"
        bus = self.bus(secrets=[secret])
        for cut in range(1, len(secret)):
            bus.emit(phase="run", event="note", status="ok", message=secret[:cut])
            bus.emit(phase="run", event="note", status="ok", message=secret[cut:])
            joined = bus.records[-2]["message"] + bus.records[-1]["message"]
            self.assertNotIn(secret, joined)
            self.assertNotIn(secret, json.dumps(bus.records[-2:]))
        encoded_secret = "ab/cdef"
        encoded = quote(encoded_secret, safe="")
        bus = self.bus(secrets=[encoded_secret])
        for cut in range(1, len(encoded)):
            bus.emit(phase="run", event="note", status="ok", message=encoded[:cut])
            bus.emit(phase="run", event="note", status="ok", message=encoded[cut:])
            joined = bus.records[-2]["message"] + bus.records[-1]["message"]
            self.assertNotIn(encoded_secret, joined)
            self.assertNotIn(encoded, joined)
        cases = [
            ("Pa+ss%41word", "GET /cb?code=Pa%2Bss%2541word HTTP/1.1"),
            ("ab%41cd", "ab%2541cd"),
            ("a+b%c1234", "redirect https://h/x?state=a%2Bb%25c1234&n=1"),
            ("hunter2+go!", "GET /cb?code=hunter2%2Bgo%21 100%"),
        ]
        for secret, text in cases:
            redacted = secrets_mgr.redact_text(text, [secret])
            self.assertNotIn(secret, redacted, text)
            self.assertIn("<redacted>", redacted)
            redactor = secrets_mgr.StreamingRedactor([secret])
            streamed = ""
            for index in range(0, len(text), 3):
                streamed += redactor.push(text[index:index + 3])
            streamed += redactor.push("", final=True)
            self.assertNotIn(secret, streamed, text)
            self.assertIn("<redacted>", streamed)
            odd = "b%\r" + quote(secret, safe="")
            self.assertNotIn(secret, secrets_mgr.redact_text(odd, [secret]))

    def test_dl11_mapping_keys_are_redacted(self):
        secret = "canary9876"
        bus = self.bus(secrets=[secret])
        bus.emit(phase="run", event="note", status="ok", message="ok", detail={secret: "ok"})
        bus.emit(phase="run", event="note", status="ok", message="ok", **{secret: "ok"})
        blob = json.dumps(bus.records)
        self.assertNotIn(secret, blob)
        self.assertIn("<redacted>", blob)

    def test_dl11_option_like_operand_and_duplicate_action_have_no_side_effect(self):
        events_py = SCRIPTS / "deploy_local" / "py" / "events.py"
        deploy = self.root / "deploy"
        deploy.mkdir()
        env = {"MEGA2_DEPLOY_DIR": str(deploy), "HOME": str(self.root), "TMPDIR": str(self.root), "PATH": "/usr/bin:/bin"}
        missing = subprocess.run(
            [sys.executable, "-I", "-B", str(events_py), "cli", "--events", "--project", "--dry-run"],
            cwd=SCRIPTS, env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(missing.returncode, 2, missing.stderr)
        self.assertIn("UNKNOWN_ARGUMENT", missing.stderr)
        self.assertFalse((deploy / "secrets").exists())
        repeated = subprocess.run(
            [sys.executable, "-I", "-B", str(events_py), "cli", "--events", "--dry-run", "deploy", "deploy"],
            cwd=SCRIPTS, env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(repeated.returncode, 2, repeated.stderr)
        self.assertFalse((deploy / "secrets").exists())

    def test_dl11_archive_locked_during_append(self):
        bus = self.bus(log_dir=self.root / "logs", persist=True, stderr=io.StringIO())
        self.addCleanup(bus.close)
        write_all = events._write_all
        with bus.log_path.open("rb") as observer:
            def checked_write(fd, payload):
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(observer, fcntl.LOCK_SH | fcntl.LOCK_NB)
                write_all(fd, payload)

            with mock.patch.object(events, "_write_all", checked_write):
                bus.emit(phase="run", event="note", status="ok", message="saved")
            fcntl.flock(observer, fcntl.LOCK_SH | fcntl.LOCK_NB)
            self.assertEqual(json.load(observer), bus.records[0])

    def test_dl11_partial_log_tail_does_not_corrupt_the_next_record(self):
        log_dir = self.root / "secrets" / "mega2"
        log_dir.mkdir(parents=True)
        os.chmod(log_dir, 0o700)
        stale = log_dir / "deploy-local.log"
        stale.write_bytes(b"{")
        os.chmod(stale, 0o600)
        bus = self.bus(log_dir=log_dir, persist=True)
        self.addCleanup(bus.close)
        bus.emit(phase="run", event="note", status="ok", message="hello")
        lines = [line for line in stale.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(lines), 1)
        record = json.loads(lines[0])
        self.assertEqual(record["message"], "hello")
        self.assertEqual(record["seq"], 1)

    def test_dl11_installer_flags_and_repeated_secret_file_are_not_captured(self):
        secret = "m2-evt-shell-canary-009"
        secret_path = self.root / "secret"
        secret_path.write_text(secret, encoding="utf-8")
        os.chmod(secret_path, 0o600)
        other = self.root / "other-secret"
        other.write_text(secret + "-b", encoding="utf-8")
        os.chmod(other, 0o600)
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        stub = bin_dir / "docker"
        stub.write_text("#!/bin/sh\necho '{\"Server\":{\"ApiVersion\":\"1.45\"}}'\n", encoding="utf-8")
        os.chmod(stub, 0o700)
        env = {
            "PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
            "HOME": str(self.root / "home"),
            "TMPDIR": str(self.root),
            "MEGA2_DEPLOY_DIR": str(self.root / "deploy"),
            "LANG": "C",
        }
        (self.root / "home").mkdir()
        (self.root / "deploy").mkdir()
        script = ROOT / "deploy-local.sh"
        spec = "test.password={0}".format(secret_path)
        base = ["--non-interactive", "--mode=storage-only", "--secret-file", spec]
        for extra in (
            ["--yes"],
            ["--set", "deployment.mode=storage-only"],
            ["--unset", "deployment.project_name"],
            ["--config", str(self.root / "missing.json")],
            ["--confirm-wipe"],
            ["--regenerate-secrets"],
            ["--accept-drift"],
            ["--secret-file", "database.password={0}".format(other)],
        ):
            run = subprocess.run(
                [str(script)] + base + extra,
                cwd=str(ROOT), env=env, capture_output=True, text=True, check=False, timeout=180,
            )
            blob = run.stdout + run.stderr
            self.assertNotIn("unknown option: --yes", blob)
            self.assertNotIn("unknown option: --set", blob)
            self.assertNotIn("unknown option: --unset", blob)
            self.assertNotIn("unknown option: --config", blob)
            self.assertNotIn("unknown option: --confirm-wipe", blob)
            self.assertNotIn("unknown option: --regenerate-secrets", blob)
            self.assertNotIn("unknown option: --accept-drift", blob)
            self.assertNotIn("unknown option: --secret-file", blob)
            self.assertNotIn("Duplicate option is not accepted.", blob)

    def test_dl11_one_char_splits_and_open_userinfo_do_not_leak(self):
        secret = "abcdefgh"
        bus = self.bus(secrets=[secret], events=True)
        for ch in secret:
            bus.emit(phase="run", event="note", status="ok", message=ch)
        joined = "".join(record["message"] for record in bus.records)
        self.assertNotIn(secret, joined)
        self.assertNotIn(secret, json.dumps(bus.records))
        redactor = secrets_mgr.StreamingRedactor([])
        first = redactor.push("https://user:" + ("x" * 40))
        self.assertNotIn("x" * 8, first)
        rest = redactor.push("@example.test", final=True)
        blob = first + rest
        self.assertNotIn("x" * 8, blob)
        self.assertIn("<redacted>", blob)

    def test_dl11_form_plus_and_nested_percent_are_redacted(self):
        secret = "ab+c d"
        text = "GET /?q=ab%2Bc+d HTTP/1.1"
        redacted = secrets_mgr.redact_text(text, [secret])
        self.assertNotIn(secret, redacted)
        self.assertNotIn("ab%2Bc+d", redacted)
        self.assertIn("<redacted>", redacted)
        nested = secrets_mgr.redact_text("GET /?q=ab%25252Fcd HTTP/1.1", ["ab/cd"])
        self.assertNotIn("ab/cd", nested)
        self.assertNotIn("ab%25252Fcd", nested)
        self.assertIn("<redacted>", nested)

    def test_dl11_saved_project_symlink_and_hardlink_logs(self):
        deploy = self.root / "deploy"
        deploy.mkdir()
        (deploy / "deploy-state.json").write_text(
            json.dumps({"schema_version": 1, "values": {"deployment.project_name": "alpha"}}),
            encoding="utf-8",
        )
        os.chmod(deploy / "deploy-state.json", 0o600)
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        stub = bin_dir / "docker"
        stub.write_text("#!/bin/sh\necho '{\"Server\":{\"ApiVersion\":\"1.45\"}}'\n", encoding="utf-8")
        os.chmod(stub, 0o700)
        env = {
            "PATH": str(bin_dir) + os.pathsep + "/usr/bin:/bin",
            "HOME": str(self.root),
            "TMPDIR": str(self.root),
            "MEGA2_DEPLOY_DIR": str(deploy),
            "LANG": "C",
        }
        events_py = SCRIPTS / "deploy_local" / "py" / "events.py"
        run = subprocess.run(
            [sys.executable, "-I", "-B", str(events_py), "cli", "--events", "--mode=storage-only"],
            cwd=SCRIPTS, env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(run.returncode, 2, run.stderr)
        self.assertTrue((deploy / "secrets" / "alpha" / "deploy-local.log").is_file())
        self.assertFalse((deploy / "secrets" / "mega2").exists())
        other = self.root / "other"
        other.mkdir()
        linked = self.root / "linked"
        linked.mkdir()
        (linked / "secrets").symlink_to(other)
        link_env = dict(env, MEGA2_DEPLOY_DIR=str(linked))
        refused = subprocess.run(
            [sys.executable, "-I", "-B", str(events_py), "cli", "--events", "--mode=storage-only"],
            cwd=SCRIPTS, env=link_env, capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(refused.returncode, 0)
        self.assertFalse(any(other.rglob("*")))
        log_dir = self.root / "hard"
        log_dir.mkdir()
        os.chmod(log_dir, 0o700)
        target = log_dir / "deploy-local.log"
        target.write_text("keep\n", encoding="utf-8")
        os.chmod(target, 0o600)
        os.link(target, log_dir / "alias.log")
        with self.assertRaises(OSError):
            events.open_private_log(target)
        self.assertEqual(target.read_text(encoding="utf-8"), "keep\n")

    def test_dl11_bogus_secret_key_and_json_subcommand_routing(self):
        secret_path = self.root / "secret"
        secret_path.write_text("canary-bogus-key", encoding="utf-8")
        os.chmod(secret_path, 0o600)
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        docker_log = self.root / "docker.log"
        stub = bin_dir / "docker"
        stub.write_text(
            "#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$DOCKER_STUB_LOG\"\nexit 1\n",
            encoding="utf-8",
        )
        os.chmod(stub, 0o700)
        deploy = self.root / "deploy"
        deploy.mkdir()
        env = {
            "PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
            "HOME": str(self.root / "home"),
            "TMPDIR": str(self.root / "tmp"),
            "DOCKER_STUB_LOG": str(docker_log),
            "MEGA2_DEPLOY_DIR": str(deploy),
            "LANG": "C",
        }
        (self.root / "home").mkdir()
        (self.root / "tmp").mkdir()
        script = ROOT / "deploy-local.sh"
        bogus = subprocess.run(
            [str(script), "--non-interactive", "--mode=storage-only",
             "--secret-file", "bogus.key={0}".format(secret_path)],
            cwd=str(ROOT), env=env, capture_output=True, text=True, check=False, timeout=180,
        )
        self.assertEqual(bogus.returncode, 2, bogus.stderr)
        self.assertIn("UNKNOWN_OPTION", bogus.stderr)
        self.assertFalse(docker_log.exists() and docker_log.read_text(encoding="utf-8").strip())
        self.assertFalse((deploy / "secrets").exists())
        routed = subprocess.run(
            [str(script), "status", "--json"],
            cwd=str(ROOT), env=env, capture_output=True, text=True, check=False, timeout=180,
        )
        blob = routed.stdout + routed.stderr
        self.assertNotIn("live deploy is not open in this slice", blob)
        self.assertNotIn('"schema_version":1', routed.stdout.replace(" ", ""))
        missing = subprocess.run(
            [str(script), "--events", "--dry-run", "--config", str(self.root / "missing.json"),
             "--mode=storage-only"],
            cwd=str(ROOT), env=env, capture_output=True, text=True, check=False, timeout=180,
        )
        self.assertNotEqual(missing.returncode, 0, missing.stdout)
        self.assertNotIn("dry-run complete", missing.stdout + missing.stderr)
        for sub_cmd in (
            ["backup", "--json"],
            ["foo", "--json"],
            ["update", "--check", "--json"],
            ["config", "show", "--json"],
        ):
            sub_res = subprocess.run(
                [str(script), *sub_cmd],
                cwd=str(ROOT), env=env, capture_output=True, text=True, check=False, timeout=180,
            )
            self.assertNotEqual(sub_res.returncode, 0, f"{sub_cmd} exited 0: stdout={sub_res.stdout!r} stderr={sub_res.stderr!r}")
            self.assertTrue((sub_res.stdout + sub_res.stderr).strip(), f"{sub_cmd} produced empty output")

    def test_dl11_corrupt_generation_stays_strict(self):
        root = self.root / "secrets" / "mega2"
        root.mkdir(parents=True)
        os.chmod(self.root / "secrets", 0o700)
        os.chmod(root, 0o700)
        marker = root / ".generation.json"
        marker.write_text("{corrupt", encoding="utf-8")
        os.chmod(marker, 0o600)
        with self.assertRaises(secrets_mgr.Refusal) as caught:
            secrets_mgr._read_generation_strict(root)
        self.assertEqual(caught.exception.code, "INVALID_PUBLISH_RECORD")
        self.assertTrue(hasattr(secrets_mgr, "_assert_committed_live_publication"))

    def _docker_env(self, stub_body, deploy_name="deploy"):
        bin_dir = self.root / (deploy_name + "-bin")
        bin_dir.mkdir()
        docker_log = self.root / (deploy_name + "-docker.log")
        stub = bin_dir / "docker"
        stub.write_text(stub_body, encoding="utf-8")
        os.chmod(stub, 0o700)
        home = self.root / (deploy_name + "-home")
        home.mkdir()
        deploy = self.root / deploy_name
        deploy.mkdir()
        env = {
            "PATH": str(bin_dir) + os.pathsep + "/usr/bin:/bin",
            "HOME": str(home),
            "TMPDIR": str(self.root),
            "DOCKER_STUB_LOG": str(docker_log),
            "MEGA2_DEPLOY_DIR": str(deploy),
            "LANG": "C",
        }
        return env, docker_log, deploy, home

    def test_dl11_double_percent_split_does_not_leak(self):
        secret = "abcdefgh"
        encoded = "%2561%2562%2563%2564%2565%2566%2567%2568"
        redactor = secrets_mgr.StreamingRedactor([secret])
        first = redactor.push(encoded[:37])
        second = redactor.push(encoded[37:], final=True)
        joined = first + second
        self.assertNotEqual(joined, encoded)
        self.assertNotIn(secret, unquote(unquote(joined)))
        self.assertNotIn(encoded, joined)
        log_dir = self.root / "secrets" / "mega2"
        bus = self.bus(secrets=[secret], events=True, log_dir=log_dir, persist=True)
        self.addCleanup(bus.close)
        bus.emit(phase="run", event="note", status="ok", message=encoded[:20])
        bus.emit(phase="run", event="note", status="ok", message=encoded[20:])
        sealed = bus.records[0]["message"] + bus.records[1]["message"]
        disk = bus.log_path.read_text(encoding="utf-8")
        self.assertNotIn(secret, unquote(unquote(sealed)))
        self.assertNotIn(encoded, sealed)
        self.assertNotIn(encoded, disk)
        self.assertNotIn(secret, disk)

    def test_dl11_protocol_code_survives_secret_suffix_c(self):
        secret = "m2-evt-canary-" + "0" * 23 + "c"
        secret_path = self.root / "secret"
        secret_path.write_text(secret, encoding="utf-8")
        os.chmod(secret_path, 0o600)
        env, docker_log, deploy, _home = self._docker_env(
            "#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$DOCKER_STUB_LOG\"\n"
            "echo 'Cannot connect to the Docker daemon' >&2\nexit 1\n",
            "faultc",
        )
        env["DOCKER_HOST"] = "unix://missing"
        script = ROOT / "deploy-local.sh"
        fault = subprocess.run(
            [str(script), "--non-interactive", "--mode=storage-only",
             "--secret-file", "test.password={0}".format(secret_path)],
            cwd=str(ROOT), env=env, capture_output=True, text=True, check=False, timeout=180,
        )
        self.assertNotEqual(fault.returncode, 0, fault.stderr)
        logs = list((deploy / "secrets" / "mega2").glob("*.log"))
        self.assertGreaterEqual(len(logs), 1)
        records = []
        blob = fault.stdout + "\n" + fault.stderr + "\n" + logs[0].read_text(encoding="utf-8")
        for line in blob.splitlines():
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                records.append(json.loads(line))
        self.assertTrue(any(item.get("code") == "DOCKER_UNREACHABLE" for item in records))
        self.assertTrue(any(item.get("event") == "secret_resolved" and item.get("key") == "test.password" for item in records))
        self.assertNotIn("<redacted>ode", blob)
        self.assertNotIn(secret, blob)
        self.assertTrue(docker_log.read_text(encoding="utf-8").strip())

    def test_dl11_concurrent_emit_assigns_unique_seq(self):
        bus = self.bus()
        errors = []

        def worker(label):
            try:
                bus.emit(phase="run", event="note", status="ok", message=label)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=("one",)), threading.Thread(target=worker, args=("two",))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        self.assertEqual(errors, [])
        seqs = [record["seq"] for record in bus.records]
        self.assertEqual(sorted(seqs), [1, 2])
        self.assertEqual(len(set(seqs)), 2)

    def test_dl11_underscore_content_length_omits_percent(self):
        self.assertIsNone(events.total_from_headers({"Content-Length": "1_0"}))
        bus = self.bus()
        record = bus.progress(
            phase="run", event="transfer", message="stream",
            current=5, total=events.total_from_headers({"Content-Length": "1_0"}), kind="stream",
        )
        self.assertIsNone(record["total"])
        self.assertNotIn("percent", record)

    def test_dl11_open_userinfo_buffer_stays_bounded(self):
        redactor = secrets_mgr.StreamingRedactor([])
        redactor.push("https://user:")
        for _ in range(8):
            redactor.push("x" * 1024)
            self.assertLessEqual(len(redactor.buf), redactor._buffer_cap())
        rest = redactor.push("@example.test", final=True)
        self.assertNotIn("x" * 8, rest)
        self.assertLessEqual(len(redactor.buf), redactor._buffer_cap())

    def test_dl11_installer_actions_keep_base_contract(self):
        secret = "m2-evt-parity-action-01"
        secret_path = self.root / "secret"
        secret_path.write_text(secret, encoding="utf-8")
        os.chmod(secret_path, 0o600)
        env, _docker_log, _deploy, _home = self._docker_env(
            "#!/bin/sh\necho '{\"Server\":{\"ApiVersion\":\"1.45\"}}'\n",
            "actions",
        )
        script = ROOT / "deploy-local.sh"
        spec = "test.password={0}".format(secret_path)
        # Pinned installer contract: these actions never belong to the event slice.
        cases = (
            (["config", "show"], 0),
            (["config", "defaults"], 2),
            (["wipe"], 2),
            (["--dump-defaults"], 2),
        )
        for extra, expected_rc in cases:
            argv = ["--non-interactive", "--mode=storage-only", "--secret-file", spec] + extra
            head = subprocess.run(
                [str(script)] + argv, cwd=str(ROOT), env=env, capture_output=True, text=True, check=False, timeout=180,
            )
            blob = head.stdout + head.stderr
            self.assertNotIn("UNKNOWN_SUBCOMMAND", blob)
            self.assertNotIn("unknown option: --dump-defaults", blob)
            self.assertNotIn("unknown token: config", blob)
            self.assertNotIn("unknown token: wipe", blob)
            self.assertEqual(head.returncode, expected_rc, extra)
            self.assertNotIn('"schema_version":1', head.stdout.replace(" ", ""))

    def test_dl11_fault_reference_errors_before_docker(self):
        env, docker_log, deploy, _home = self._docker_env(
            "#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$DOCKER_STUB_LOG\"\nexit 0\n", "references",
        )
        for spec, code, key in (
            ("test.password=", "INVALID_SECRET_REFERENCE", "test.password"),
            ("test.password", "INVALID_SECRET_REFERENCE", None),
            ("bogus.key=/unused", "UNKNOWN_OPTION", "bogus.key"),
            ("deployment.mode=/unused", "NOT_A_SECRET_OPTION", "deployment.mode"),
        ):
            with self.subTest(spec=spec):
                run = subprocess.run(
                    [str(ROOT / "deploy-local.sh"), "--non-interactive", "--mode=storage-only",
                     "--secret-file=" + spec], cwd=ROOT, env=env, capture_output=True, text=True, timeout=180,
                )
                self.assertEqual(run.returncode, 2, run.stderr)
                error = json.loads(run.stderr)["error"]
                self.assertEqual(error["code"], code)
                self.assertEqual(error.get("key"), key)
        self.assertFalse(docker_log.exists())
        self.assertFalse((deploy / "secrets").exists())

    def test_dl11_project_shorthand_json_parse_error(self):
        env, docker_log, deploy, _home = self._docker_env(
            "#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$DOCKER_STUB_LOG\"\nexit 0\n", "shorthand",
        )
        run = subprocess.run(
            [str(ROOT / "deploy-local.sh"), "-p", "foo", "--json", "--mode=storage-only"],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=180,
        )
        self.assertEqual(run.returncode, 2, run.stderr)
        self.assertEqual(json.loads(run.stderr)["error"]["code"], "UNKNOWN_ARGUMENT")
        self.assertFalse(docker_log.exists())
        self.assertFalse((deploy / "secrets").exists())

    def test_dl11_fault_secret_errors_match_installer(self):
        env, docker_log, deploy, home = self._docker_env(
            "#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$DOCKER_STUB_LOG\"\n"
            "echo '{\"Server\":{\"ApiVersion\":\"1.45\"}}'\n",
            "parity",
        )
        script = ROOT / "deploy-local.sh"
        good = self.root / "good-secret"
        good.write_text("m2-evt-parity-secret", encoding="utf-8")
        os.chmod(good, 0o600)
        home_secret = home / "pw"
        home_secret.write_text("m2-evt-parity-secret", encoding="utf-8")
        os.chmod(home_secret, 0o600)
        loose = self.root / "loose-secret"
        loose.write_text("m2-evt-parity-secret", encoding="utf-8")
        os.chmod(loose, 0o644)
        short = self.root / "short-secret"
        short.write_text("short", encoding="utf-8")
        os.chmod(short, 0o600)
        tiny = self.root / "tiny-secret"
        tiny.write_text("ab", encoding="utf-8")
        os.chmod(tiny, 0o600)

        def run(args, extra_env=None):
            merged = dict(env)
            if extra_env:
                merged.update(extra_env)
            return subprocess.run(
                [str(script)] + args, cwd=str(ROOT), env=merged, capture_output=True, text=True, check=False, timeout=180,
            )

        tilde = run(["--non-interactive", "--mode=storage-only", "--secret-file", "test.password=~/pw"])
        self.assertNotIn("UNSAFE_CREDENTIAL_FILE", tilde.stdout + tilde.stderr)
        insecure = run(["--non-interactive", "--mode=storage-only", "--secret-file", "test.password={0}".format(loose)])
        self.assertEqual(insecure.returncode, 2, insecure.stderr)
        self.assertIn("INSECURE_SECRET_FILE", insecure.stderr)
        missing = run(["--non-interactive", "--mode=storage-only", "--secret-file", "test.password={0}".format(self.root / "missing")])
        self.assertEqual(missing.returncode, 2, missing.stderr)
        self.assertIn("SECRET_FILE_OPEN_FAILED", missing.stderr)
        two = run(["--non-interactive", "--mode=storage-only", "--secret-file", "test.password={0}".format(tiny)])
        self.assertEqual(two.returncode, 2, two.stderr)
        self.assertIn("INVALID_VALUE", two.stderr)
        docker_log.write_text("", encoding="utf-8")
        bogus = run(["--non-interactive", "--mode=bogus", "--secret-file", "test.password={0}".format(good)])
        self.assertEqual(bogus.returncode, 2, bogus.stderr)
        self.assertIn("INVALID_VALUE", bogus.stderr)
        self.assertEqual(docker_log.read_text(encoding="utf-8"), "")
        docker_log.write_text("", encoding="utf-8")
        up_shape = run(
            ["--non-interactive", "--mode=storage-only", "--secret-file", "test.password={0}".format(short)],
            {"DOCKER_HOST": "unix://missing", "PATH": env["PATH"]},
        )
        self.assertEqual(up_shape.returncode, 2, up_shape.stderr)
        self.assertIn("INVALID_VALUE", up_shape.stderr)
        self.assertEqual(
            [line for line in docker_log.read_text(encoding="utf-8").splitlines() if line.strip()],
            ["version"],
        )
        # Replace docker stub with a down stub for the short-secret case.
        stub = Path(env["PATH"].split(os.pathsep)[0]) / "docker"
        stub.write_text(
            "#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$DOCKER_STUB_LOG\"\n"
            "echo 'Cannot connect to the Docker daemon' >&2\nexit 1\n",
            encoding="utf-8",
        )
        os.chmod(stub, 0o700)
        docker_log.write_text("", encoding="utf-8")
        down = run(
            ["--non-interactive", "--mode=storage-only", "--secret-file", "test.password={0}".format(short)],
            {"DOCKER_HOST": "unix://missing"},
        )
        self.assertEqual(down.returncode, 2, down.stderr)
        self.assertIn("INVALID_VALUE", down.stderr)
        self.assertNotIn("secret_resolved", down.stdout + down.stderr)
        self.assertFalse((deploy / "secrets").exists())
        # The last call is recorded on its own and its argv is checked.
        self.assertEqual(
            [line for line in docker_log.read_text(encoding="utf-8").splitlines() if line.strip()],
            ["version"],
        )

    def test_dl11_quote_forms_split_records_do_not_leak(self):
        secret = "p@ss/w0rd!x/yz"
        forms = (
            quote(secret),
            quote_plus(secret),
            quote(secret, safe="!*'()~-_."),
        )
        for encoded in forms:
            bus = self.bus(secrets=[secret])
            for cut in range(1, len(encoded)):
                bus.emit(phase="run", event="note", status="ok", message=encoded[:cut])
                bus.emit(phase="run", event="note", status="ok", message=encoded[cut:])
                joined = bus.records[-2]["message"] + bus.records[-1]["message"]
                self.assertNotIn(secret, unquote(joined.replace("+", " ")))
                self.assertNotIn(secret, joined)
        bus = self.bus(secrets=[secret])
        encoded = quote(secret)
        bus.emit(phase="p", event="e", status="s", message="GET /cb?code=" + encoded[:7])
        bus.emit(phase="p", event="e", status="s", message=encoded[7:] + "&n=1")
        joined = bus.records[0]["message"] + bus.records[1]["message"]
        self.assertNotIn(secret, unquote(joined))

    def test_dl11_project_flag_is_rejected_before_write(self):
        secret = "m2-evt-project-flag-01"
        secret_path = self.root / "secret"
        secret_path.write_text(secret, encoding="utf-8")
        os.chmod(secret_path, 0o600)
        env, _log, deploy, _home = self._docker_env(
            "#!/bin/sh\necho 'Cannot connect to the Docker daemon' >&2\nexit 1\n",
            "project",
        )
        env["DOCKER_HOST"] = "unix://missing"
        script = ROOT / "deploy-local.sh"
        run = subprocess.run(
            [str(script), "--non-interactive", "--mode=storage-only",
             "--secret-file", "test.password={0}".format(secret_path), "--project", "alpha"],
            cwd=str(ROOT), env=env, capture_output=True, text=True, check=False, timeout=180,
        )
        self.assertEqual(run.returncode, 2, run.stderr)
        self.assertIn("UNKNOWN_ARGUMENT", run.stderr)
        self.assertFalse((deploy / "secrets" / "alpha").exists())

    def test_dl11_events_dry_run_does_not_claim_installer_success(self):
        secret = "m2-evt-dry-run-claim-01"
        secret_path = self.root / "secret"
        secret_path.write_text(secret, encoding="utf-8")
        os.chmod(secret_path, 0o600)
        env, _log, deploy, _home = self._docker_env(
            "#!/bin/sh\necho '{\"Server\":{\"ApiVersion\":\"1.45\"}}'\n",
            "dryclaim",
        )
        (deploy / "deploy-state.json").write_text("{corrupt", encoding="utf-8")
        script = ROOT / "deploy-local.sh"
        run = subprocess.run(
            [str(script), "--non-interactive", "--dry-run", "--events",
             "--secret-file", "test.password={0}".format(secret_path),
             "deploy", "--mode=storage-only"],
            cwd=str(ROOT), env=env, capture_output=True, text=True, check=False, timeout=180,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        lines = self._dry_events(run.stdout)
        self.assertTrue(any(item.get("event") == "dry_run" and item.get("status") == "skipped" for item in lines))
        self.assertNotIn("dry-run complete", run.stdout)
        self.assertTrue(any("installer dry-run not executed" in item.get("message", "") for item in lines))
        self.assertFalse(any(path.name == "deploy-local.log" for path in deploy.rglob("*")))

    def _events_cli_env(self, stub_body, deploy=None):
        bin_dir = self.root / "bin"
        bin_dir.mkdir(exist_ok=True)
        stub = bin_dir / "docker"
        stub.write_text(stub_body, encoding="utf-8")
        os.chmod(stub, 0o700)
        if deploy is None:
            deploy = self.root / "deploy"
            deploy.mkdir(exist_ok=True)
        docker_log = self.root / "docker.log"
        env = {
            "PATH": str(bin_dir) + os.pathsep + "/usr/bin:/bin",
            "HOME": str(self.root),
            "TMPDIR": str(self.root),
            "DOCKER_STUB_LOG": str(docker_log),
            "MEGA2_DEPLOY_DIR": str(deploy),
            "LANG": "C",
        }
        return env, docker_log, deploy

    def test_dl11_short_accepted_secret_is_protected(self):
        short = "Q7z"
        log_dir = self.root / "secrets" / "mega2"
        bus = self.bus(log_dir=log_dir, persist=True, events=True, secrets=[short])
        self.addCleanup(bus.close)
        bus.emit(phase="preflight", event="docker", status="error",
                 message="diagnostic Q7z / %51%37%7A end",
                 stage="preflight", code="DOCKER_UNREACHABLE", terminal=True)
        blob = json.dumps(bus.records) + bus.log_path.read_text(encoding="utf-8")
        self.assertNotIn(short, blob)
        self.assertNotIn("%51%37%7A", blob)
        self.assertIn("<redacted>", blob)
        self.assertEqual(bus.records[0]["code"], "DOCKER_UNREACHABLE")
        secret_path = self.root / "smtp"
        secret_path.write_text(short, encoding="utf-8")
        os.chmod(secret_path, 0o600)
        env, _docker_log, _deploy = self._events_cli_env(
            "#!/bin/sh\necho '{\"Server\":{\"ApiVersion\":\"1.45\"}}'\n"
        )
        events_py = SCRIPTS / "deploy_local" / "py" / "events.py"
        run = subprocess.run(
            [sys.executable, "-I", "-B", str(events_py), "cli", "--events", "--dry-run",
             "--secret-file", "megaui.smtp_password={0}".format(secret_path)],
            cwd=SCRIPTS, env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        lines = self._dry_events(run.stdout)
        self.assertTrue(any(item.get("key") == "megaui.smtp_password" for item in lines))
        self.assertNotIn(short, run.stdout + run.stderr)

    def test_dl11_oversized_open_spans_stay_discarded(self):
        redactor = secrets_mgr.StreamingRedactor([])
        out = redactor.push("password=" + "x" * 4096 + "ENDMARKER1234567") + redactor.push("", final=True)
        self.assertNotIn("ENDMARKER", out)
        self.assertNotIn("x" * 8, out)
        self.assertIn("<redacted>", out)
        for prefix, filler in (("password=", "x"), ("token:", "y"), ("postgres://user:pw@host/", "z")):
            for total in (6000, 20000):
                redactor = secrets_mgr.StreamingRedactor([])
                out = redactor.push(prefix)
                for index in range(0, total, 100):
                    out += redactor.push(filler * min(100, total - index))
                out += redactor.push("", final=True)
                self.assertNotIn(filler * 8, out, prefix)
                self.assertLessEqual(len(redactor.buf), redactor._buffer_cap())
        redactor = secrets_mgr.StreamingRedactor([])
        out = redactor.push("password=")
        for _ in range(60):
            out += redactor.push("x" * 100)
        out += redactor.push(" visible-tail", final=True)
        self.assertNotIn("x" * 8, out)
        self.assertIn("visible-tail", out)

    def test_dl11_incomplete_escape_splits_do_not_leak(self):
        secret = "p@ss*word#1!x"
        forms = {
            "form": quote_plus(secret),
            "component": quote(secret, safe="!*'()~-._"),
            "double_form": quote(quote_plus(secret)),
            "partial": "".join(quote(ch, safe="") if index % 2 == 0 else ch
                              for index, ch in enumerate(secret)),
        }
        redactor = secrets_mgr.StreamingRedactor([secret])
        joined = redactor.push("GET /cb?a=p%40ss*word%231%2") + redactor.push("1x&n=1", final=True)
        self.assertNotIn(secret, joined)
        self.assertNotIn("%40ss", joined)
        self.assertIn("<redacted>", joined)
        for name, encoded in forms.items():
            for cut in range(1, len(encoded)):
                redactor = secrets_mgr.StreamingRedactor([secret])
                streamed = redactor.push(encoded[:cut]) + redactor.push(encoded[cut:], final=True)
                self.assertNotIn(secret, streamed, name)
                self.assertNotIn(encoded, streamed, name)
                self.assertIn("<redacted>", streamed, name)

    def test_dl11_partial_utf8_at_every_stream_cut(self):
        prefix = "abcdefghijklmnopqrst"
        for secret, encoded in (
            ("Zürich:Straße/2026", quote("Zürich:Straße/2026", safe=":/")),
            (prefix + "中Z9", prefix + "%E4%b8%ADZ9"),
            (prefix + "😀Z9", prefix + "%f0%9F%98%80Z9"),
        ):
            secrets_mgr.clear_runtime_secrets()
            bus = self.bus(secrets=[secret])
            for form in (encoded, quote(encoded, safe=":/")):
                text = "dsn=" + form + " next words follow here in the log\n"
                for cut in range(1, len(text)):
                    with self.subTest(form=form, cut=cut):
                        out = bus.redact(text[:cut], final=False) + bus.redact(text[cut:], final=False)
                        out += bus.redact("", final=True)
                        self.assertNotIn(secret, unquote(unquote(out)))
                        self.assertEqual(out, "dsn=<redacted> next words follow here in the log\n")
                out = "".join(bus.redact(ch, final=False) for ch in text) + bus.redact("")
                self.assertEqual(out, "dsn=<redacted> next words follow here in the log\n")

    def test_dl11_double_encoded_form_space_is_redacted(self):
        secret = " XZ+Z59Z"
        text = "a=%2BXZ%252BZ59Z"
        redacted = secrets_mgr.redact_text(text, [secret])
        self.assertNotIn(secret, redacted)
        self.assertNotIn("XZ%252BZ59Z", redacted)
        self.assertIn("<redacted>", redacted)
        redactor = secrets_mgr.StreamingRedactor([secret])
        out = ""
        for index in range(0, len(text), 4):
            out += redactor.push(text[index:index + 4])
        out += redactor.push("", final=True)
        self.assertNotIn(secret, out)
        self.assertNotIn("XZ%252BZ59Z", out)

    def test_dl11_controlled_fields_survive_secret_edges(self):
        alphabet = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
        for char in alphabet:
            for secret in (char + "q7XwKp-hello", "q7XwKp-hello" + char):
                secrets_mgr.clear_runtime_secrets()
                bus = self.bus(secrets=[secret])
                resolved = bus.emit(
                    phase="secrets", event="secret_resolved", status="ok",
                    message="secret resolved", key="test.password",
                    provenance="secret-file", value="<redacted>", terminal=True,
                )
                fault = bus.emit(
                    phase="preflight", event="docker", status="error",
                    message="Cannot connect to the Docker daemon",
                    stage="preflight", code="DOCKER_UNREACHABLE", terminal=True,
                )
                fixed = "".join(
                    str(record.get(field, ""))
                    for record in (resolved, fault)
                    for field in ("phase", "event", "status", "key", "code", "stage", "provenance", "message")
                )
                self.assertNotIn("<redacted>", fixed)
                self.assertEqual(resolved["phase"], "secrets")
                self.assertEqual(resolved["event"], "secret_resolved")
                self.assertEqual(resolved["status"], "ok")
                self.assertEqual(resolved["key"], "test.password")
                self.assertEqual(resolved["provenance"], "secret-file")
                self.assertEqual(resolved["value"], "<redacted>")
                self.assertEqual(resolved["message"], "secret resolved")
                self.assertEqual(fault["phase"], "preflight")
                self.assertEqual(fault["event"], "docker")
                self.assertEqual(fault["status"], "error")
                self.assertEqual(fault["code"], "DOCKER_UNREACHABLE")
                self.assertEqual(fault["stage"], "preflight")
                self.assertEqual(fault["message"], "Cannot connect to the Docker daemon")
                self.assertNotIn(secret, json.dumps(bus.records))

    def test_dl11_secret_inside_a_protocol_constant_is_refused(self):
        log_dir = self.root / "secrets" / "mega2"
        with self.assertRaises(events.schema.ConfigError) as caught:
            self.bus(log_dir=log_dir, persist=True, secrets=["docker"])
        self.assertEqual(caught.exception.code, "SECRET_NOT_PROTECTABLE")
        self.assertFalse(log_dir.exists())
        secret_path = self.root / "smtp"
        secret_path.write_text("docker", encoding="utf-8")
        os.chmod(secret_path, 0o600)
        env, _docker_log, deploy = self._events_cli_env(
            "#!/bin/sh\necho '{\"Server\":{\"ApiVersion\":\"1.45\"}}'\n"
        )
        events_py = SCRIPTS / "deploy_local" / "py" / "events.py"
        run = subprocess.run(
            [sys.executable, "-I", "-B", str(events_py), "cli", "--events",
             "--secret-file", "megaui.smtp_password={0}".format(secret_path)],
            cwd=SCRIPTS, env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(run.returncode, 2, run.stderr)
        self.assertIn("SECRET_NOT_PROTECTABLE", run.stderr)
        self.assertEqual(run.stdout, "")
        self.assertFalse((deploy / "secrets").exists())

    def test_dl11_empty_deploy_dir_env_uses_the_installer_default(self):
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        stub = bin_dir / "docker"
        stub.write_text("#!/bin/sh\necho 'Cannot connect to the Docker daemon' >&2\nexit 1\n", encoding="utf-8")
        os.chmod(stub, 0o700)
        home = self.root / "home"
        home.mkdir()
        cwd = self.root / "cwd"
        cwd.mkdir()
        env = {
            "PATH": str(bin_dir) + os.pathsep + "/usr/bin:/bin",
            "HOME": str(home),
            "TMPDIR": str(self.root),
            "MEGA2_DEPLOY_DIR": "",
            "LANG": "C",
        }
        events_py = SCRIPTS / "deploy_local" / "py" / "events.py"
        run = subprocess.run(
            [sys.executable, "-I", "-B", str(events_py), "cli", "--events", "--mode=storage-only"],
            cwd=str(cwd), env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(run.returncode, 1, run.stderr)
        self.assertTrue((home / ".mega2" / "secrets" / "mega2" / "deploy-local.log").is_file())
        self.assertFalse((cwd / "secrets").exists())
        self.assertEqual(sorted(path.name for path in cwd.iterdir()), [])

    def test_dl11_events_path_validates_an_explicit_mode(self):
        env, docker_log, deploy = self._events_cli_env(
            "#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$DOCKER_STUB_LOG\"\n"
            "echo '{\"Server\":{\"ApiVersion\":\"1.45\"}}'\n"
        )
        events_py = SCRIPTS / "deploy_local" / "py" / "events.py"
        for extra in (["--dry-run"], []):
            run = subprocess.run(
                [sys.executable, "-I", "-B", str(events_py), "cli", "--events"] + extra
                + ["deploy", "--mode=bogus"],
                cwd=SCRIPTS, env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(run.returncode, 2, run.stderr)
            self.assertIn("INVALID_VALUE", run.stderr)
            self.assertEqual(run.stdout, "")
            self.assertFalse((deploy / "secrets").exists())
        self.assertFalse(docker_log.exists() and docker_log.read_text(encoding="utf-8").strip())

    def test_dl11_project_log_directory_symlink_is_refused(self):
        deploy = self.root / "deploy"
        (deploy / "secrets").mkdir(parents=True)
        target = self.root / "elsewhere"
        target.mkdir()
        (deploy / "secrets" / "mega2").symlink_to(target)
        env, _docker_log, _deploy = self._events_cli_env(
            "#!/bin/sh\necho '{\"Server\":{\"ApiVersion\":\"1.45\"}}'\n",
            deploy=deploy,
        )
        events_py = SCRIPTS / "deploy_local" / "py" / "events.py"
        run = subprocess.run(
            [sys.executable, "-I", "-B", str(events_py), "cli", "--events", "--mode=storage-only"],
            cwd=SCRIPTS, env=env, capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(run.returncode, 0, run.stderr)
        self.assertIn("UNSAFE_PATH", run.stderr)
        self.assertEqual(sorted(path.name for path in target.iterdir()), [])

    def test_dl11_emit_lock_serializes_writers(self):
        bus = self.bus()
        gate = threading.Barrier(2, timeout=2.0)
        state = {"timed_out": False}
        original = bus._validate

        def gated(record):
            try:
                gate.wait()
            except threading.BrokenBarrierError:
                state["timed_out"] = True
            return original(record)

        bus._validate = gated
        errors = []

        def worker(label):
            try:
                bus.emit(phase="run", event="note", status="ok", message=label)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(label,)) for label in ("one", "two")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(errors, [])
        self.assertTrue(state["timed_out"])
        self.assertEqual(sorted(record["seq"] for record in bus.records), [1, 2])
        self.assertEqual(sorted(record["message"] for record in bus.records), ["one", "two"])

