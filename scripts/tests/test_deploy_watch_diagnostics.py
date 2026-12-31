"""DL-13 ps --all matrix, init semantics, triage order, and process reaping."""
import errno
import json
import os
from pathlib import Path
import pty
import select
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from io import StringIO

SCRIPTS = Path(__file__).resolve().parents[1]
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SCRIPTS))
from deploy_local.py import deploy_watch, events

WEB_CONFIG = json.dumps({"services": {"web": {}}})
WEB_PS = json.dumps([{"ID": "w1", "Service": "web", "State": "running"}])


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, interval):
        self.now += interval


class Proc:
    def __init__(self, chunks=None, exit_after=None):
        self.chunks = list(chunks or [])
        self.exit_after = exit_after
        self.polls = 0
        self.children = []
        self.terminated = False
        self.waited = False
        self.observed = {"statuses": {}, "tail": ""}

    def drain(self):
        if self.chunks:
            return self.chunks.pop(0)
        return b""

    def poll(self):
        if self.terminated:
            return -15
        self.polls += 1
        if self.exit_after is not None and self.polls >= self.exit_after:
            return 0
        return None

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.terminated = True

    def wait(self, timeout=None):
        self.waited = True
        self.terminated = True
        return 0


class Child:
    def __init__(self):
        self.terminated = False
        self.waited = False

    def poll(self):
        return 0 if self.terminated else None

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.terminated = True

    def wait(self, timeout=None):
        self.waited = True
        self.terminated = True
        return 0


def _stub_docker(bin_dir, body):
    stub = bin_dir / "docker"
    stub.write_text(body, encoding="utf-8")
    os.chmod(stub, 0o700)
    return stub


def _run_pty(argv, env, timeout=20):
    pid, fd = pty.fork()
    if pid == 0:
        os.execvpe(argv[0], argv, env)
        os._exit(1)
    data = bytearray()
    exited = False
    status = None
    try:
        deadline = time.monotonic() + timeout
        while True:
            if time.monotonic() >= deadline:
                raise AssertionError(data.decode(errors="replace"))
            waiting, raw_status = os.waitpid(pid, os.WNOHANG)
            if waiting:
                status = raw_status
                exited = True
            if select.select([fd], [], [], 0.2)[0]:
                try:
                    chunk = os.read(fd, 8192)
                except OSError as err:
                    if err.errno != errno.EIO:
                        raise
                    chunk = b""
                if chunk:
                    data.extend(chunk)
                    continue
            if exited:
                break
        return os.waitstatus_to_exitcode(status), data.decode(errors="replace").replace("\r", "")
    finally:
        if not exited:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        os.close(fd)


class DeployWatchTests(unittest.TestCase):
    def test_dl13_drains_up_output_without_blocking(self):
        proc = Proc(chunks=[b"up-line\n"], exit_after=2)
        seen = []

        def ps_fn(argv):
            seen.append(list(argv))
            return "[]"

        clock = Clock()
        bus = events.EventBus(persist=False, clock=clock)
        result = deploy_watch.watch_deploy(
            proc=proc, ps_fn=ps_fn, timeout=5, bus=bus, clock=clock, sleep=clock.sleep,
        )
        self.assertEqual(result["drained"], b"up-line\n")
        self.assertGreaterEqual(result["polls"], 2)
        self.assertTrue(any(record["event"] == "deploy.output" for record in bus.records))
        self.assertFalse(result["volumes_deleted"])

    def test_dl13_ps_json_array_matches_exact_id(self):
        rows = deploy_watch.parse_ps(
            '[{"ID":"abc","Service":"mega2"},{"ID":"abcd","Service":"other"}]'
        )
        self.assertEqual(deploy_watch.match_container(rows, "abc")["Service"], "mega2")
        self.assertIsNone(deploy_watch.match_container(rows, "ab"))
        ndjson = '{"ID":"abc","State":"running"}\n{"ID":"zzz","State":"exited"}\n'
        parsed = deploy_watch.parse_ps(ndjson)
        self.assertEqual([deploy_watch.container_id(row) for row in parsed], ["abc", "zzz"])
        self.assertEqual(deploy_watch.PS_ARGV, ["docker", "compose", "ps", "--all", "--format", "json"])

    def test_dl13_waiting_for_dependency(self):
        waiting = deploy_watch.waiting_for(
            {"postgres": "service_healthy"}, {"postgres": "Running"},
        )
        self.assertEqual(waiting, "Waiting for postgres")
        ready = deploy_watch.waiting_for(
            {"postgres": "service_healthy"}, {"postgres": "Running/Healthy"},
        )
        self.assertIsNone(ready)
        started = deploy_watch.waiting_for(
            {"redis": "service_started"}, {"redis": "Running"},
        )
        self.assertIsNone(started)

    def test_dl13_website_db_init_completed(self):
        completed = deploy_watch.init_status(
            "website-db-init", {"State": {"Status": "exited", "ExitCode": 0}},
        )
        failed = deploy_watch.init_status(
            "website-db-init", {"State": {"Status": "exited", "ExitCode": 1}},
        )
        self.assertEqual(completed, "Completed")
        self.assertEqual(failed, "Failed")

    def test_dl13_rustfs_init_early_exit_fails(self):
        early = deploy_watch.init_status(
            "rustfs-init", {"State": {"Status": "exited", "ExitCode": 0}},
        )
        healthy = deploy_watch.init_status(
            "rustfs-init",
            {"State": {"Status": "running", "Health": {"Status": "healthy"}, "ExitCode": 0}},
        )
        self.assertEqual(early, "Failed")
        self.assertEqual(healthy, "Running/Healthy")

    def test_dl13_rustfs_exit_overrides_consumer_completion(self):
        for mixed in (False, True):
            graph = {"web": {"rustfs-init": "service_completed_successfully"}, "rustfs-init": {}}
            if mixed:
                graph["api"] = {"rustfs-init": "service_healthy"}
            condition = deploy_watch._condition_map(deploy_watch.validate_depends(graph))["rustfs-init"]
            row = {"State": {"Status": "exited", "ExitCode": 0}}
            self.assertEqual(deploy_watch.init_status("rustfs-init", row, condition), "Failed")

    def test_dl13_polls_ps_all(self):
        proc = Proc(exit_after=3)
        seen = []

        def ps_fn(argv):
            seen.append(list(argv))
            return "[]"

        clock = Clock()
        bus = events.EventBus(persist=False, clock=clock)
        result = deploy_watch.watch_deploy(
            proc=proc, ps_fn=ps_fn, timeout=5, bus=bus, clock=clock, sleep=clock.sleep,
        )
        self.assertGreaterEqual(result["polls"], 2)
        self.assertGreaterEqual(len(seen), 2)
        self.assertTrue(all("--all" in argv and "json" in argv for argv in seen))
        self.assertTrue(all("rm" not in argv for argv in seen))

    def test_dl13_root_cause_sorted_before_downstream(self):
        order = deploy_watch.triage([
            {"name": "mega2", "waiting_for": "postgres", "failed": False},
            {"name": "postgres", "failed": True},
            {"name": "redis", "waiting_for": "postgres", "failed": False},
        ])
        self.assertEqual(order[0], "postgres")
        self.assertLess(order.index("postgres"), order.index("mega2"))
        self.assertLess(order.index("postgres"), order.index("redis"))

    def test_dl13_timeout_reaps_subprocesses(self):
        proc = Proc()
        child = Child()
        proc.children.append(child)
        clock = Clock()
        bus = events.EventBus(persist=False, clock=clock)
        result = deploy_watch.watch_deploy(
            proc=proc, ps_fn=lambda argv: "[]", timeout=0.05, bus=bus,
            clock=clock, sleep=clock.sleep, interval=0.03,
        )
        self.assertTrue(result["timed_out"])
        self.assertTrue(result["reaped"])
        self.assertTrue(proc.terminated)
        self.assertTrue(proc.waited)
        self.assertTrue(child.terminated)
        self.assertTrue(child.waited)
        self.assertFalse(result["volumes_deleted"])
        self.assertTrue(all("rm" not in argv and "volume" not in argv for argv in result["commands"]))

    def test_dl13_diagnostic_not_dropped_and_tail_redacted(self):
        secret = "m2-watch-canary-0099"
        stdout, stderr = StringIO(), StringIO()
        clock = Clock()
        bus = events.EventBus(
            persist=False, events=True, stdout=stdout, stderr=stderr, clock=clock, secrets=[secret],
        )
        for index in range(30):
            bus.emit(
                phase="deploy", event="progress", status="running", message=str(index),
                kind="progress", terminal=False,
            )
        order = deploy_watch.diagnostic_lines(
            [
                {"name": "mega2", "waiting_for": "postgres", "failed": False},
                {"name": "postgres", "failed": True},
            ],
            "tail " + secret,
            bus,
        )
        self.assertEqual(order[0], "postgres")
        self.assertTrue(any(
            record["event"] == "diagnostics.order" and record["status"] == "error"
            for record in bus.records
        ))
        blob = stdout.getvalue() + stderr.getvalue() + bus.records[-1]["message"]
        self.assertNotIn(secret, blob)
        self.assertIn("<redacted>", bus.records[-1]["message"])
        bus.close()
        self.assertIn("<redacted>", stderr.getvalue())
        self.assertLess(order.index("postgres"), order.index("mega2"))

    def test_dl13_pty_orders_postgres_before_mega2(self):
        secret = "m2-watch-pty-canary-77"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            config = json.dumps({"services": {
                "mega2": {"depends_on": {"postgres": {"condition": "service_healthy"}}},
                "postgres": {},
            }})
            rows = json.dumps([
                {"ID": "m", "Service": "mega2", "State": "created"},
                {"ID": "p", "Service": "postgres", "State": "exited", "ExitCode": 1},
            ])
            secret_file = root / "secret.txt"
            secret_file.write_text(secret + "\n", encoding="utf-8")
            os.chmod(secret_file, 0o600)
            _stub_docker(
                bin_dir,
                "#!/bin/sh\n"
                "case \"$*\" in\n"
                "  *'config --format json'*) printf '%s\\n' '" + config + "' ;;\n"
                "  *'ps --all --format json'*) printf '%s\\n' '" + rows + "' ;;\n"
                "  *'up -d'*) printf '%s\\n' '" + secret + "'; exit 1 ;;\n"
                "  *) exit 0 ;;\n"
                "esac\n",
            )
            env = dict(os.environ, TMPDIR=tmp, HOME=tmp,
                       PATH=str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
                       PYTHONDONTWRITEBYTECODE="1")
            rc, text = _run_pty(
                [str(ROOT / "deploy-local.sh"), "watch", "--timeout", "5", "--interval", "0.1",
                 "--secret-file", "database.external_mega2_url=" + str(secret_file)],
                env,
            )
            self.assertNotEqual(rc, 0, text)
            self.assertNotIn(secret, text)
            self.assertIn("<redacted>", text)
            diagnostic = None
            for line in text.splitlines():
                if "postgres" in line and "mega2" in line and "Waiting for" not in line:
                    diagnostic = line
                    break
            self.assertIsNotNone(diagnostic, text)
            self.assertLess(diagnostic.index("postgres"), diagnostic.index("mega2"))
            self.assertIn("mega2: Waiting for postgres", text)

    def test_dl13_shell_watch_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            _stub_docker(
                bin_dir,
                "#!/bin/sh\n"
                "case \"$*\" in\n"
                "  *'config --format json'*) printf '%s\\n' '" + WEB_CONFIG + "' ;;\n"
                "  *'ps --all --format json'*) printf '%s\\n' '" + WEB_PS + "' ;;\n"
                "  *) exit 0 ;;\n"
                "esac\n",
            )
            env = dict(os.environ, TMPDIR=tmp, HOME=tmp,
                       PATH=str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
            script = ROOT / "deploy-local.sh"
            self.assertTrue(script.is_file(), script)
            run = subprocess.run(
                [str(script), "watch", "--timeout", "10", "--interval", "0.1"],
                cwd=str(ROOT), env=env, capture_output=True, text=True, check=False, timeout=180,
            )
            self.assertEqual(run.returncode, 0, run.stderr)

    def test_dl13_compose_ps_flat_state_and_status_transitions_never_dropped(self):
        polls = [
            json.dumps([
                {"ID": "c1", "Service": "postgres", "State": "running", "Health": "healthy"},
                {"ID": "c2", "Service": "rustfs-init", "State": "exited", "ExitCode": 0},
                {"ID": "c3", "Service": "website-db-init", "State": "exited", "ExitCode": 0},
            ]),
        ]
        proc = Proc(chunks=["中文".encode("utf-8")[:2], "中文".encode("utf-8")[2:]], exit_after=1)
        clock = Clock()
        stdout, stderr = StringIO(), StringIO()
        bus = events.EventBus(persist=False, events=True, stdout=stdout, stderr=stderr, clock=clock)
        for idx in range(5):
            bus.emit(phase="deploy", event="progress", status="running", message=str(idx), kind="progress", terminal=False)
        res = deploy_watch.watch_deploy(
            proc=proc, ps_fn=lambda _argv: polls[0], timeout=5, bus=bus, clock=clock, sleep=clock.sleep,
            depends={"postgres": {}, "rustfs-init": {}, "website-db-init": {}},
        )
        self.assertEqual(res["statuses"]["postgres"], "Running/Healthy")
        self.assertEqual(res["statuses"]["rustfs-init"], "Failed")
        self.assertEqual(res["statuses"]["website-db-init"], "Completed")
        status_events = [r for r in bus.records if r["event"] == "deploy.status"]
        self.assertEqual(len(status_events), 3)
        bus.close()
        self.assertIn("postgres: Running/Healthy", stderr.getvalue())
        self.assertIn("中文", "".join(r["message"] for r in bus.records))

    def test_dl13_reap_escalates_to_kill_on_timeout(self):
        class StubbornProc(Proc):
            def __init__(self):
                super().__init__()
                self.killed = False

            def wait(self, timeout=None):
                if not self.killed:
                    raise subprocess.TimeoutExpired(cmd="up", timeout=timeout)
                self.waited = True
                return -9

            def kill(self):
                self.killed = True

        p = StubbornProc()
        self.assertTrue(deploy_watch.reap(p))
        self.assertTrue(p.killed)
        self.assertTrue(p.waited)

    def test_dl13_shell_watch_with_events_reaches_watch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            _stub_docker(
                bin_dir,
                "#!/bin/sh\ncase \"$*\" in\n"
                "  *'config --format json'*) printf '%s\\n' '" + WEB_CONFIG + "' ;;\n"
                "  *'ps --all --format json'*) printf '%s\\n' '" + WEB_PS + "' ;;\n"
                "  *) exit 0 ;;\n"
                "esac\n",
            )
            env = dict(os.environ, TMPDIR=tmp, HOME=tmp, PATH=str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
            run = subprocess.run(
                [str(ROOT / "deploy-local.sh"), "watch", "--timeout", "10", "--interval", "0.1", "--events"],
                cwd=str(ROOT), env=env, capture_output=True, text=True, check=False, timeout=180,
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            recs = [json.loads(line) for line in run.stdout.splitlines() if line.strip()]
            self.assertTrue(any(r["event"] == "deploy.finished" for r in recs))

    def test_dl13_failed_up_and_rustfs_exit_are_not_success(self):
        proc = Proc(exit_after=1)
        proc.poll = lambda: 17
        clock = Clock()
        bus = events.EventBus(persist=False, clock=clock)
        result = deploy_watch.watch_deploy(
            proc=proc, ps_fn=lambda argv: "[]", timeout=5, bus=bus,
            clock=clock, sleep=clock.sleep, depends={"mega2": {"postgres": "service_healthy"}},
        )
        self.assertEqual(result["exit_code"], 17)
        self.assertFalse(result["timed_out"])
        early = Proc(exit_after=5)
        rows = json.dumps([{"ID": "r1", "Service": "rustfs-init", "State": "exited", "ExitCode": 0}])
        failed = deploy_watch.watch_deploy(
            proc=early, ps_fn=lambda argv: rows, timeout=30, bus=events.EventBus(persist=False, clock=clock),
            clock=clock, sleep=clock.sleep, interval=1, depends={"rustfs-init": {}},
        )
        self.assertEqual(failed["statuses"]["rustfs-init"], "Failed")
        self.assertEqual(failed["exit_code"], 1)
        self.assertLess(failed["polls"], 5)

    def test_dl13_created_is_pending_until_dependencies_are_healthy(self):
        depends = {"rustfs-init": {"rustfs": "service_healthy"}, "rustfs": {}}
        polls = [
            json.dumps([
                {"ID": "new", "Service": "rustfs-init", "State": "created"},
                {"ID": "r", "Service": "rustfs", "State": "running", "Health": "starting"},
            ]),
            json.dumps([
                {"ID": "new", "Service": "rustfs-init", "State": "running"},
                {"ID": "r", "Service": "rustfs", "State": "running", "Health": "healthy"},
            ]),
        ]

        def ps_fn(_argv):
            return polls[0] if len(polls) == 1 else polls.pop(0)

        clock = Clock()
        bus = events.EventBus(persist=False, clock=clock)
        result = deploy_watch.watch_deploy(
            proc=Proc(exit_after=3), ps_fn=ps_fn, timeout=10, bus=bus,
            clock=clock, sleep=clock.sleep, interval=0.1, depends=depends,
        )
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["statuses"].get("rustfs-init"), "Running")
        self.assertEqual(result["statuses"].get("rustfs"), "Running/Healthy")
        self.assertFalse(any(r["event"] == "deploy.status" and r["status"] == "error" for r in bus.records))

    def test_dl13_stale_pre_up_exit_is_not_an_early_failure(self):
        depends = {"rustfs-init": {"rustfs": "service_healthy"}, "rustfs": {}}
        rows = [
            json.dumps([
                {"ID": "old", "Service": "rustfs-init", "State": "exited", "ExitCode": 137},
                {"ID": "r", "Service": "rustfs", "State": "running", "Health": "healthy"},
            ]),
            json.dumps([
                {"ID": "new", "Service": "rustfs-init", "State": "running"},
                {"ID": "r", "Service": "rustfs", "State": "running", "Health": "healthy"},
            ]),
        ]

        def ps_fn(_argv):
            return rows.pop(0) if len(rows) > 1 else rows[0]

        clock = Clock()
        result = deploy_watch.watch_deploy(
            proc=Proc(exit_after=2), ps_fn=ps_fn, timeout=10,
            bus=events.EventBus(persist=False, clock=clock), clock=clock, sleep=clock.sleep,
            depends=depends, baseline_ids={"rustfs-init": {"old"}},
        )
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["statuses"]["rustfs-init"], "Running")
        self.assertFalse(any(status == "Failed" for status in result["statuses"].values()))

    def test_dl13_waiting_frames_are_emitted_once_per_change(self):
        rows = [
            json.dumps([
                {"ID": "m", "Service": "mega2", "State": "created"},
                {"ID": "p", "Service": "postgres", "State": "running", "Health": "starting"},
            ]),
            json.dumps([
                {"ID": "m", "Service": "mega2", "State": "running", "Health": "healthy"},
                {"ID": "p", "Service": "postgres", "State": "running", "Health": "healthy"},
            ]),
        ]

        def ps_fn(_argv):
            return rows.pop(0) if len(rows) > 1 else rows[0]

        clock = Clock()
        bus = events.EventBus(persist=False, clock=clock)
        result = deploy_watch.watch_deploy(
            proc=Proc(exit_after=3), ps_fn=ps_fn, timeout=10, bus=bus,
            clock=clock, sleep=clock.sleep, interval=0.05,
            depends={"mega2": {"postgres": "service_healthy"}, "postgres": {}},
        )
        waits = [r for r in bus.records if "Waiting for" in r["message"]]
        self.assertEqual(len(waits), 1)
        self.assertEqual(waits[0]["message"], "mega2: Waiting for postgres")
        self.assertEqual(waits[0]["service"], "mega2")
        self.assertEqual(result["statuses"]["mega2"], "Running/Healthy")
        self.assertTrue(any(r["event"] == "deploy.status" and "dependencies ready" in r["message"] for r in bus.records))

    def test_dl13_streaming_redaction_covers_split_and_multiline_secrets(self):
        secret = "alpha-secret\nbravo-secret\ncharlie-secret"
        payload = ("prefix " + secret + " suffix").encode("utf-8")
        cut = payload.index(b"bravo") + 2
        stdout, stderr = StringIO(), StringIO()
        clock = Clock()
        bus = events.EventBus(
            persist=False, events=True, stdout=stdout, stderr=stderr, clock=clock, secrets=[secret],
        )
        result = deploy_watch.watch_deploy(
            proc=Proc(chunks=[payload[:cut], payload[cut:]], exit_after=1),
            ps_fn=lambda _argv: "[]", timeout=5, bus=bus, clock=clock, sleep=clock.sleep,
        )
        bus.close()
        blob = stdout.getvalue() + stderr.getvalue() + "\n".join(r["message"] for r in bus.records)
        self.assertNotIn("bravo-secret", blob)
        self.assertNotIn("charlie-secret", blob)
        self.assertIn("<redacted>", blob)
        self.assertEqual(result["drained"], payload)
        self.assertNotIn("bravo-secret", result["tail"])

    def test_dl13_compose_config_failure_never_starts_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            marker = root / "up-called"
            _stub_docker(
                bin_dir,
                "#!/bin/sh\n"
                "case \"$*\" in\n"
                "  *'config --format json'*) exit 1 ;;\n"
                "  *'up -d'*) touch '" + str(marker) + "' ; exit 0 ;;\n"
                "  *) echo '[]' ;;\n"
                "esac\n",
            )
            env = dict(os.environ, TMPDIR=tmp, HOME=tmp, PATH=str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
            run = subprocess.run(
                [str(ROOT / "deploy-local.sh"), "watch", "--timeout", "5", "--interval", "0.1"],
                cwd=str(ROOT), env=env, capture_output=True, text=True, check=False, timeout=60,
            )
            self.assertNotEqual(run.returncode, 0)
            self.assertFalse(marker.exists())
            self.assertIn("COMPOSE_CONFIG_FAILED", run.stderr)

    def test_dl13_cli_timeout_emits_ordered_diagnostics(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            config = json.dumps({"services": {
                "mega2": {"depends_on": {"postgres": {"condition": "service_healthy"}}},
                "postgres": {},
            }})
            rows = json.dumps([
                {"ID": "m", "Service": "mega2", "State": "created"},
                {"ID": "p", "Service": "postgres", "State": "running", "Health": "unhealthy"},
            ])
            _stub_docker(
                bin_dir,
                "#!/bin/sh\n"
                "case \"$*\" in\n"
                "  *'config --format json'*) printf '%s\\n' '" + config + "' ;;\n"
                "  *'ps --all --format json'*) printf '%s\\n' '" + rows + "' ;;\n"
                "  *'up -d'*) sleep 30 ;;\n"
                "  *) exit 0 ;;\n"
                "esac\n",
            )
            env = dict(os.environ, TMPDIR=tmp, HOME=tmp, PATH=str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
            run = subprocess.run(
                [str(ROOT / "deploy-local.sh"), "watch", "--timeout", "1", "--interval", "0.1", "--events"],
                cwd=str(ROOT), env=env, capture_output=True, text=True, check=False, timeout=60,
            )
            self.assertEqual(run.returncode, 1, run.stderr)
            recs = [json.loads(line) for line in run.stdout.splitlines() if line.strip().startswith("{")]
            self.assertTrue(any(r["event"] == "diagnostics.order" for r in recs), run.stdout)
            order = [r for r in recs if r["event"] == "diagnostics.order"][0]["message"]
            self.assertLess(order.index("postgres"), order.index("mega2"))

    def test_dl13_sigterm_reaps_up_process_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            pid_file = root / "up.pid"
            _stub_docker(
                bin_dir,
                "#!/bin/sh\n"
                "case \"$*\" in\n"
                "  *'config --format json'*) printf '%s\\n' '" + WEB_CONFIG + "' ;;\n"
                "  *'ps --all --format json'*) printf '%s\\n' '" + WEB_PS + "' ;;\n"
                "  *'up -d'*) echo $$ > '" + str(pid_file) + "'; exec sleep 30 ;;\n"
                "  *) exit 0 ;;\n"
                "esac\n",
            )
            env = dict(os.environ, TMPDIR=tmp, HOME=tmp, PATH=str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
            watcher = subprocess.Popen(
                [str(ROOT / "deploy-local.sh"), "watch", "--timeout", "30", "--interval", "0.1"],
                cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                start_new_session=True,
            )
            try:
                deadline = time.monotonic() + 15
                while not pid_file.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(pid_file.exists(), "up was not started")
                up_pid = int(pid_file.read_text().strip())
                os.killpg(watcher.pid, signal.SIGTERM)
                out, err = watcher.communicate(timeout=15)
                self.assertNotEqual(watcher.returncode, 0, err)
                time.sleep(0.1)
                with self.assertRaises(ProcessLookupError):
                    os.kill(up_pid, 0)
                blob = out + err
                self.assertTrue("diagnostics" in blob or "cancelled" in blob)
                self.assertNotEqual(watcher.returncode, 0, blob)
            finally:
                if watcher.poll() is None:
                    watcher.kill()
                if watcher.stdout:
                    watcher.stdout.close()
                if watcher.stderr:
                    watcher.stderr.close()
                try:
                    watcher.wait(timeout=2)
                except Exception:
                    pass

    def test_dl13_real_process_group_is_killed(self):
        code = (
            "import os, signal, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "time.sleep(30)\n"
        )
        proc = deploy_watch._UpProcess([sys.executable, "-I", "-B", "-c", code])
        try:
            self.assertTrue(deploy_watch.reap(proc))
            self.assertFalse(deploy_watch._group_alive(proc.proc.pid))
        finally:
            proc.close()
            try:
                os.killpg(proc.proc.pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                proc.wait(timeout=2)
            except Exception:
                pass

    def test_dl13_same_id_restart_reports_completed_and_failed(self):
        depends = {
            "rustfs-init": {},
            "website-db-init": {},
            "consumer": {"website-db-init": "service_completed_successfully"},
        }
        polls = [
            json.dumps([
                {"ID": "r", "Service": "rustfs-init", "State": "exited", "ExitCode": 1,
                 "StartedAt": "t0", "FinishedAt": "t1"},
                {"ID": "w", "Service": "website-db-init", "State": "exited", "ExitCode": 0,
                 "StartedAt": "t0", "FinishedAt": "t1"},
                {"ID": "c", "Service": "consumer", "State": "created"},
            ]),
            json.dumps([
                {"ID": "r", "Service": "rustfs-init", "State": "running", "StartedAt": "t2"},
                {"ID": "w", "Service": "website-db-init", "State": "running", "StartedAt": "t2"},
                {"ID": "c", "Service": "consumer", "State": "created"},
            ]),
            json.dumps([
                {"ID": "r", "Service": "rustfs-init", "State": "exited", "ExitCode": 1,
                 "StartedAt": "t2", "FinishedAt": "t3"},
                {"ID": "w", "Service": "website-db-init", "State": "exited", "ExitCode": 0,
                 "StartedAt": "t2", "FinishedAt": "t3"},
                {"ID": "c", "Service": "consumer", "State": "running", "Health": "healthy"},
            ]),
        ]

        def ps_fn(_argv):
            return polls.pop(0) if len(polls) > 1 else polls[0]

        clock = Clock()
        result = deploy_watch.watch_deploy(
            proc=Proc(exit_after=2), ps_fn=ps_fn, timeout=10,
            bus=events.EventBus(persist=False, clock=clock), clock=clock, sleep=clock.sleep,
            depends=depends,
            baseline_ids={"rustfs-init": {"r"}, "website-db-init": {"w"}},
            baseline_rows={
                "rustfs-init": [{"ID": "r", "Service": "rustfs-init", "State": "exited",
                                 "ExitCode": 1, "StartedAt": "t0", "FinishedAt": "t1"}],
                "website-db-init": [{"ID": "w", "Service": "website-db-init", "State": "exited",
                                     "ExitCode": 0, "StartedAt": "t0", "FinishedAt": "t1"}],
            },
        )
        self.assertEqual(result["statuses"]["website-db-init"], "Completed")
        self.assertEqual(result["statuses"]["rustfs-init"], "Failed")
        self.assertEqual(result["exit_code"], 1)

    def test_dl13_clean_up_exit_waits_for_unresolved_health(self):
        polls = [
            json.dumps([
                {"ID": "m", "Service": "mega2", "State": "created"},
                {"ID": "p", "Service": "postgres", "State": "running", "Health": "starting"},
            ]),
            json.dumps([
                {"ID": "m", "Service": "mega2", "State": "running", "Health": "healthy"},
                {"ID": "p", "Service": "postgres", "State": "running", "Health": "healthy"},
            ]),
        ]

        def ps_fn(_argv):
            return polls[0] if len(polls) == 1 else polls.pop(0)

        clock = Clock()
        result = deploy_watch.watch_deploy(
            proc=Proc(exit_after=1), ps_fn=ps_fn, timeout=10,
            bus=events.EventBus(persist=False, clock=clock), clock=clock, sleep=clock.sleep,
            interval=0.1, depends={"mega2": {"postgres": "service_healthy"}, "postgres": {}},
        )
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["statuses"]["postgres"], "Running/Healthy")
        self.assertGreaterEqual(result["polls"], 2)

    def test_dl13_empty_config_and_failed_ps_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            marker = root / "up-called"
            _stub_docker(
                bin_dir,
                "#!/bin/sh\n"
                "case \"$*\" in\n"
                "  *'config --format json'*) echo '{\"services\": {}}' ;;\n"
                "  *'up -d'*) touch '" + str(marker) + "' ; exit 0 ;;\n"
                "  *) echo '[]' ;;\n"
                "esac\n",
            )
            env = dict(os.environ, TMPDIR=tmp, HOME=tmp, PATH=str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
            run = subprocess.run(
                [str(ROOT / "deploy-local.sh"), "watch", "--timeout", "5", "--interval", "0.1"],
                cwd=str(ROOT), env=env, capture_output=True, text=True, check=False, timeout=60,
            )
            self.assertNotEqual(run.returncode, 0)
            self.assertFalse(marker.exists())
            _stub_docker(
                bin_dir,
                "#!/bin/sh\n"
                "case \"$*\" in\n"
                "  *'config --format json'*) printf '%s\\n' '" + WEB_CONFIG + "' ;;\n"
                "  *'ps --all --format json'*) printf '%s\\n' '" + WEB_PS + "'; exit 1 ;;\n"
                "  *'up -d'*) touch '" + str(marker) + "' ; exit 0 ;;\n"
                "  *) exit 0 ;;\n"
                "esac\n",
            )
            failed = subprocess.run(
                [str(ROOT / "deploy-local.sh"), "watch", "--timeout", "5", "--interval", "0.1", "--events"],
                cwd=str(ROOT), env=env, capture_output=True, text=True, check=False, timeout=60,
            )
            self.assertNotEqual(failed.returncode, 0)
            self.assertFalse(marker.exists())
            self.assertIn("diagnostics.order", failed.stdout)

    def test_dl13_sanitized_tail_survives_64k_boundary(self):
        secret = "alpha-secret\nbravo-secret"
        payload = secret.encode("utf-8") + (b"x" * 65524)
        stdout, stderr = StringIO(), StringIO()
        clock = Clock()
        bus = events.EventBus(
            persist=False, events=True, stdout=stdout, stderr=stderr, clock=clock, secrets=[secret],
        )
        result = deploy_watch.watch_deploy(
            proc=Proc(chunks=[payload], exit_after=1),
            ps_fn=lambda _argv: "[]", timeout=5, bus=bus, clock=clock, sleep=clock.sleep,
        )
        order = deploy_watch.diagnostic_lines(
            [{"name": "web", "failed": True}], result["tail"], bus, presanitized=True,
        )
        bus.close()
        blob = stdout.getvalue() + stderr.getvalue() + result["tail"] + bus.records[-1]["message"]
        self.assertEqual(order[0], "web")
        self.assertNotIn("bravo-secret", blob)
        self.assertNotIn(secret, blob)
        self.assertLessEqual(len(result["tail"].encode("utf-8")), 64 * 1024)

    def test_dl13_exact_id_pin_is_not_replaced_by_prefix(self):
        rows = json.dumps([{"ID": "abcd", "Service": "mega2", "State": "running"}])
        clock = Clock()
        result = deploy_watch.watch_deploy(
            proc=Proc(exit_after=2), ps_fn=lambda _argv: rows, timeout=5,
            bus=events.EventBus(persist=False, clock=clock), clock=clock, sleep=clock.sleep,
            depends={"mega2": {}}, target_ids={"mega2": "abc"}, pinned_ids={"mega2"},
        )
        self.assertEqual(result["statuses"]["mega2"], "Unknown")
        self.assertEqual(result["exit_code"], 1)

    def test_dl13_row_without_id_is_unknown(self):
        rows = json.dumps([{"Service": "web", "State": "running"}])
        clock = Clock()
        result = deploy_watch.watch_deploy(
            proc=Proc(exit_after=2), ps_fn=lambda _argv: rows, timeout=5,
            bus=events.EventBus(persist=False, clock=clock), clock=clock, sleep=clock.sleep,
            depends={"web": {}},
        )
        self.assertEqual(result["statuses"]["web"], "Unknown")
        self.assertEqual(result["exit_code"], 1)

    def test_dl13_cli_secret_and_cancel_keep_diagnostics(self):
        secret = "cli-watch-secret-canary"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            secret_file = root / "secret.txt"
            secret_file.write_text(secret + "\n", encoding="utf-8")
            os.chmod(secret_file, 0o600)
            log_dir = root / "logs"
            _stub_docker(
                bin_dir,
                "#!/bin/sh\n"
                "case \"$*\" in\n"
                "  *'config --format json'*) printf '%s\\n' '" + WEB_CONFIG + "' ;;\n"
                "  *'ps --all --format json'*) printf '%s\\n' '" + WEB_PS + "' ;;\n"
                "  *'up -d'*) printf '%s\\n' '" + secret + "'; exit 1 ;;\n"
                "  *) exit 0 ;;\n"
                "esac\n",
            )
            env = dict(os.environ, TMPDIR=tmp, HOME=tmp, PATH=str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
            run = subprocess.run(
                [str(ROOT / "deploy-local.sh"), "watch", "--timeout", "5", "--interval", "0.1",
                 "--events", "--secret-file", "database.external_mega2_url=" + str(secret_file),
                 "--log-dir", str(log_dir)],
                cwd=str(ROOT), env=env, capture_output=True, text=True, check=False, timeout=60,
            )
            blob = run.stdout + run.stderr
            self.assertNotEqual(run.returncode, 0)
            self.assertNotIn(secret, blob)
            self.assertIn("diagnostics.order", run.stdout)
            if log_dir.exists():
                for path in log_dir.rglob("*"):
                    if path.is_file():
                        self.assertNotIn(secret, path.read_text(encoding="utf-8", errors="replace"))

    def test_dl13_hung_ps_is_bounded_by_deadline(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            _stub_docker(
                bin_dir,
                "#!/bin/sh\n"
                "case \"$*\" in\n"
                "  *'config --format json'*) printf '%s\\n' '" + WEB_CONFIG + "' ;;\n"
                "  *'ps --all --format json'*) sleep 30 ;;\n"
                "  *'up -d'*) exit 0 ;;\n"
                "  *) exit 0 ;;\n"
                "esac\n",
            )
            env = dict(os.environ, TMPDIR=tmp, HOME=tmp, PATH=str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
            started = time.monotonic()
            run = subprocess.run(
                [str(ROOT / "deploy-local.sh"), "watch", "--timeout", "1", "--interval", "0.1", "--events"],
                cwd=str(ROOT), env=env, capture_output=True, text=True, check=False, timeout=20,
            )
            self.assertNotEqual(run.returncode, 0)
            self.assertLess(time.monotonic() - started, 8)
            self.assertIn("diagnostics.order", run.stdout)

    def test_dl13_config_timeout_kills_descendants(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            pid_file = root / "config.pid"
            marker = root / "up-called"
            _stub_docker(
                bin_dir,
                "#!/bin/sh\n"
                "case \"$*\" in\n"
                "  *'config --format json'*) sleep 30 & echo $! > '" + str(pid_file) + "'; wait ;;\n"
                "  *'up -d'*) touch '" + str(marker) + "' ; exit 0 ;;\n"
                "  *) echo '[]' ;;\n"
                "esac\n",
            )
            env = dict(os.environ, TMPDIR=tmp, HOME=tmp, PATH=str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
            run = subprocess.run(
                [str(ROOT / "deploy-local.sh"), "watch", "--timeout", "1", "--interval", "0.1"],
                cwd=str(ROOT), env=env, capture_output=True, text=True, check=False, timeout=20,
            )
            self.assertNotEqual(run.returncode, 0)
            self.assertFalse(marker.exists())
            self.assertTrue(pid_file.exists(), "config descendant pid was not recorded")
            child = int(pid_file.read_text().strip())
            time.sleep(0.2)
            with self.assertRaises(ProcessLookupError):
                os.kill(child, 0)

    def test_dl13_malformed_ps_emits_ordered_diagnostics(self):
        clock = Clock()
        bus = events.EventBus(persist=False, clock=clock)
        result = deploy_watch.watch_deploy(
            proc=Proc(exit_after=3), ps_fn=lambda _argv: "{not-json", timeout=5,
            bus=bus, clock=clock, sleep=clock.sleep, depends={"web": {}},
        )
        self.assertEqual(result["exit_code"], 1)
        self.assertTrue(result["error"])
        deploy_watch.diagnostic_lines(
            deploy_watch._entries({"web": {}}, result["statuses"]),
            result.get("tail") or "",
            bus,
            presanitized=True,
        )
        self.assertTrue(any(record["event"] == "diagnostics.order" for record in bus.records))
        self.assertIn("web", bus.records[-1]["message"])

    def test_dl13_nonblocking_drain_returns_before_up_exits(self):
        code = (
            "import os, time\n"
            "os.write(1, b'hello\\n')\n"
            "time.sleep(2)\n"
        )
        proc = deploy_watch._UpProcess([sys.executable, "-I", "-B", "-c", code])
        try:
            started = time.monotonic()
            chunk = b""
            while time.monotonic() - started < 1.5 and b"hello" not in chunk:
                chunk += proc.drain()
                time.sleep(0.05)
            self.assertIn(b"hello", chunk)
            self.assertLess(time.monotonic() - started, 1.5)
            self.assertIsNone(proc.poll())
        finally:
            deploy_watch.reap(proc)
            proc.close()

    def test_dl13_final_unknown_is_fail_closed(self):
        clock = Clock()
        result = deploy_watch.watch_deploy(
            proc=Proc(exit_after=1), ps_fn=lambda _argv: "[]", timeout=5,
            bus=events.EventBus(persist=False, clock=clock), clock=clock, sleep=clock.sleep,
            depends={"web": {}},
        )
        self.assertEqual(result["statuses"]["web"], "Unknown")
        self.assertEqual(result["exit_code"], 1)

    def test_dl13_same_id_exitcode_change_without_stamps_or_running_poll(self):
        depends = {"website-db-init": {}, "rustfs-init": {}}
        baseline = {
            "website-db-init": [{"ID": "w", "Service": "website-db-init", "State": "exited", "ExitCode": 1}],
            "rustfs-init": [{"ID": "r", "Service": "rustfs-init", "State": "exited", "ExitCode": 0}],
        }
        polls = [
            json.dumps([
                {"ID": "w", "Service": "website-db-init", "State": "exited", "ExitCode": 0},
                {"ID": "r", "Service": "rustfs-init", "State": "exited", "ExitCode": 1},
            ]),
        ]
        clock = Clock()
        result = deploy_watch.watch_deploy(
            proc=Proc(exit_after=1), ps_fn=lambda _argv: polls[0], timeout=2,
            bus=events.EventBus(persist=False, clock=clock), clock=clock, sleep=clock.sleep,
            interval=0.1, depends=depends,
            baseline_ids={"website-db-init": {"w"}, "rustfs-init": {"r"}},
            baseline_rows=baseline,
        )
        self.assertEqual(result["statuses"]["website-db-init"], "Completed")
        self.assertEqual(result["statuses"]["rustfs-init"], "Failed")
        self.assertEqual(result["exit_code"], 1)
        self.assertFalse(result["timed_out"])

    def test_dl13_cli_inspect_detects_same_exitcode_rerun(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            depends = root / "depends.json"
            depends.write_text(json.dumps({"website-db-init": {}}), encoding="utf-8")
            stamp = root / "inspect-count"
            rows = json.dumps([
                {"ID": "w", "Service": "website-db-init", "State": "exited", "ExitCode": 0, "Status": "Exited"},
            ])
            _stub_docker(
                bin_dir,
                "#!/bin/sh\n"
                "count_file='" + str(stamp) + "'\n"
                "case \"$*\" in\n"
                "  *config*) echo '{\"services\":{\"website-db-init\":{}}}' ;;\n"
                "  *inspect*)\n"
                "    n=0; [ -f \"$count_file\" ] && n=$(cat \"$count_file\"); n=$((n+1)); echo \"$n\" > \"$count_file\"\n"
                "    if [ \"$n\" -le 1 ]; then printf '%s\\n' '{\"Status\":\"exited\",\"ExitCode\":0,\"StartedAt\":\"t0\",\"FinishedAt\":\"t1\"}';\n"
                "    else printf '%s\\n' '{\"Status\":\"exited\",\"ExitCode\":0,\"StartedAt\":\"t2\",\"FinishedAt\":\"t3\"}'; fi ;;\n"
                "  *'ps --all --format json'*) printf '%s\\n' '" + rows + "' ;;\n"
                "  *'up -d'*) exit 0 ;;\n"
                "  *) exit 0 ;;\n"
                "esac\n",
            )
            env = dict(os.environ, TMPDIR=tmp, HOME=tmp, PATH=str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
            run = subprocess.run(
                [str(ROOT / "deploy-local.sh"), "watch", "--timeout", "8", "--interval", "0.1",
                 "--depends", str(depends), "--events"],
                cwd=str(ROOT), env=env, capture_output=True, text=True, check=False, timeout=30,
            )
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertIn("website-db-init: Completed", run.stdout + run.stderr)
            self.assertTrue(stamp.exists())
            self.assertGreaterEqual(int(stamp.read_text().strip()), 2)

    def test_dl13_two_blockers_keep_downstream_after_both_roots(self):
        entries = deploy_watch._entries(
            {"mega2": {"postgres": "service_healthy", "redis": "service_healthy"}, "postgres": {}, "redis": {}},
            {"mega2": "Created", "postgres": "Failed", "redis": "Failed"},
        )
        order = deploy_watch.triage(entries)
        self.assertLess(order.index("postgres"), order.index("mega2"))
        self.assertLess(order.index("redis"), order.index("mega2"))
        mega2 = [item for item in entries if item["name"] == "mega2"][0]
        self.assertEqual(set(mega2["blockers"]), {"postgres", "redis"})

    def test_dl13_cancel_before_up_emits_diagnostics_without_traceback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            pid_file = root / "config.pid"
            marker = root / "up-called"
            _stub_docker(
                bin_dir,
                "#!/bin/sh\n"
                "case \"$*\" in\n"
                "  *'config --format json'*) sleep 30 & echo $! > '" + str(pid_file) + "'; wait ;;\n"
                "  *'up -d'*) touch '" + str(marker) + "' ; exit 0 ;;\n"
                "  *) echo '[]' ;;\n"
                "esac\n",
            )
            env = dict(os.environ, TMPDIR=tmp, HOME=tmp, PATH=str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
            watcher = subprocess.Popen(
                [str(ROOT / "deploy-local.sh"), "watch", "--timeout", "30", "--interval", "0.1", "--events"],
                cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                start_new_session=True,
            )
            try:
                deadline = time.monotonic() + 10
                while not pid_file.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(pid_file.exists(), "config probe was not started")
                child = int(pid_file.read_text().strip())
                os.killpg(watcher.pid, signal.SIGTERM)
                out, err = watcher.communicate(timeout=15)
                blob = out + err
                self.assertNotEqual(watcher.returncode, 0, blob)
                self.assertIn("diagnostics.order", out)
                self.assertIn("watch cancelled", blob)
                self.assertNotIn("Traceback", blob)
                self.assertNotIn("AttributeError", blob)
                self.assertFalse(marker.exists())
                time.sleep(0.2)
                with self.assertRaises(ProcessLookupError):
                    os.kill(child, 0)
            finally:
                if watcher.poll() is None:
                    watcher.kill()
                if watcher.stdout:
                    watcher.stdout.close()
                if watcher.stderr:
                    watcher.stderr.close()

    def test_dl13_sigterm_to_public_pid_forwards_and_reaps(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            pid_file = root / "up.pid"
            _stub_docker(
                bin_dir,
                "#!/bin/sh\n"
                "case \"$*\" in\n"
                "  *'config --format json'*) printf '%s\\n' '" + WEB_CONFIG + "' ;;\n"
                "  *'ps --all --format json'*) printf '%s\\n' '" + WEB_PS + "' ;;\n"
                "  *'up -d'*) echo $$ > '" + str(pid_file) + "'; exec sleep 30 ;;\n"
                "  *) exit 0 ;;\n"
                "esac\n",
            )
            env = dict(os.environ, TMPDIR=tmp, HOME=tmp, PATH=str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
            watcher = subprocess.Popen(
                [str(ROOT / "deploy-local.sh"), "watch", "--timeout", "20", "--interval", "0.1"],
                cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                start_new_session=True,
            )
            try:
                deadline = time.monotonic() + 15
                while not pid_file.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(pid_file.exists(), "up was not started")
                up_pid = int(pid_file.read_text().strip())
                os.kill(watcher.pid, signal.SIGTERM)
                out, err = watcher.communicate(timeout=10)
                blob = out + err
                self.assertNotEqual(watcher.returncode, 0, blob)
                self.assertTrue("cancelled" in blob or "diagnostics" in blob, blob)
                time.sleep(0.1)
                with self.assertRaises(ProcessLookupError):
                    os.kill(up_pid, 0)
            finally:
                if watcher.poll() is None:
                    watcher.kill()
                if watcher.stdout:
                    watcher.stdout.close()
                if watcher.stderr:
                    watcher.stderr.close()

    def test_dl13_waiting_frames_name_each_downstream_service(self):
        rows = json.dumps([
            {"ID": "m", "Service": "mega2", "State": "created"},
            {"ID": "w", "Service": "web", "State": "created"},
            {"ID": "p", "Service": "postgres", "State": "running", "Health": "starting"},
        ])
        clock = Clock()
        bus = events.EventBus(persist=False, clock=clock)
        result = deploy_watch.watch_deploy(
            proc=Proc(exit_after=2), ps_fn=lambda _argv: rows, timeout=0.2, bus=bus,
            clock=clock, sleep=clock.sleep, interval=0.05,
            depends={
                "mega2": {"postgres": "service_healthy"},
                "web": {"postgres": "service_healthy"},
                "postgres": {},
            },
        )
        waits = [r["message"] for r in bus.records if "Waiting for" in r["message"]]
        self.assertIn("mega2: Waiting for postgres", waits)
        self.assertIn("web: Waiting for postgres", waits)
        self.assertEqual(result["exit_code"], 1)

    def test_dl13_malformed_depends_never_starts_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            depends = root / "depends.json"
            depends.write_text(json.dumps({"mega2": {"postgres": None}, "postgres": {}}), encoding="utf-8")
            marker = root / "up-called"
            _stub_docker(
                bin_dir,
                "#!/bin/sh\n"
                "case \"$*\" in\n"
                "  *'up -d'*) touch '" + str(marker) + "' ; exit 0 ;;\n"
                "  *) echo '[]' ;;\n"
                "esac\n",
            )
            env = dict(os.environ, TMPDIR=tmp, HOME=tmp, PATH=str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
            run = subprocess.run(
                [str(ROOT / "deploy-local.sh"), "watch", "--timeout", "5", "--interval", "0.1",
                 "--depends", str(depends)],
                cwd=str(ROOT), env=env, capture_output=True, text=True, check=False, timeout=20,
            )
            self.assertNotEqual(run.returncode, 0, run.stderr)
            self.assertFalse(marker.exists())
            self.assertIn("INVALID_ARGUMENT", run.stderr)

    def test_dl13_up_output_is_drained_while_waiting(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            payload = root / "payload.txt"
            payload.write_bytes(b"x" * (3 * 1024 * 1024))
            _stub_docker(
                bin_dir,
                "#!/bin/sh\n"
                "case \"$*\" in\n"
                "  *'config --format json'*) printf '%s\\n' '" + WEB_CONFIG + "' ;;\n"
                "  *'ps --all --format json'*) printf '%s\\n' '" + WEB_PS + "' ;;\n"
                "  *'up -d'*) cat '" + str(payload) + "'; exit 0 ;;\n"
                "  *) exit 0 ;;\n"
                "esac\n",
            )
            env = dict(os.environ, TMPDIR=tmp, HOME=tmp, PATH=str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
            started = time.monotonic()
            run = subprocess.run(
                [str(ROOT / "deploy-local.sh"), "watch", "--timeout", "20", "--interval", "0.2", "--events"],
                cwd=str(ROOT), env=env, capture_output=True, text=True, check=False, timeout=30,
            )
            self.assertEqual(run.returncode, 0, (run.stderr or "")[-2000:])
            self.assertLess(time.monotonic() - started, 20)
            self.assertIn("deploy.finished", run.stdout)

    def test_dl13_recreate_race_follows_live_replacement(self):
        polls = [
            json.dumps([
                {"ID": "old", "Service": "mega2", "State": "exited", "ExitCode": 137},
                {"ID": "new", "Service": "mega2", "State": "running", "Health": "healthy"},
            ]),
        ]
        clock = Clock()
        result = deploy_watch.watch_deploy(
            proc=Proc(exit_after=1), ps_fn=lambda _argv: polls[0], timeout=5,
            bus=events.EventBus(persist=False, clock=clock), clock=clock, sleep=clock.sleep,
            depends={"mega2": {}},
            target_ids={"mega2": "old"},
        )
        self.assertEqual(result["statuses"]["mega2"], "Running/Healthy")
        self.assertEqual(result["exit_code"], 0)

    def test_dl13_unhealthy_and_exited_leaf_are_not_success(self):
        clock = Clock()
        unhealthy = deploy_watch.watch_deploy(
            proc=Proc(exit_after=1),
            ps_fn=lambda _argv: json.dumps([
                {"ID": "n", "Service": "megaui-next", "State": "running", "Health": "unhealthy"},
            ]),
            timeout=5, bus=events.EventBus(persist=False, clock=clock), clock=clock, sleep=clock.sleep,
            depends={"megaui-next": {}},
        )
        self.assertEqual(unhealthy["statuses"]["megaui-next"], "Unhealthy")
        self.assertEqual(unhealthy["exit_code"], 1)
        exited = deploy_watch.watch_deploy(
            proc=Proc(exit_after=1),
            ps_fn=lambda _argv: json.dumps([
                {"ID": "n", "Service": "megaui-next", "State": "exited", "ExitCode": 0},
            ]),
            timeout=5, bus=events.EventBus(persist=False, clock=clock), clock=clock, sleep=clock.sleep,
            depends={"megaui-next": {}},
        )
        self.assertEqual(exited["statuses"]["megaui-next"], "Exited")
        self.assertEqual(exited["exit_code"], 1)

    def test_dl13_depends_only_key_and_completed_service_started(self):
        clock = Clock()
        waiting = deploy_watch.watch_deploy(
            proc=Proc(exit_after=2),
            ps_fn=lambda _argv: json.dumps([
                {"ID": "m", "Service": "mega2", "State": "created"},
                {"ID": "p", "Service": "postgres", "State": "running", "Health": "starting"},
            ]),
            timeout=0.2, bus=events.EventBus(persist=False, clock=clock), clock=clock, sleep=clock.sleep,
            interval=0.05, depends={"mega2": {"postgres": "service_healthy"}},
        )
        self.assertEqual(waiting["statuses"]["postgres"], "Running")
        self.assertEqual(waiting["exit_code"], 1)
        ready = deploy_watch.dependency_ready("Completed", "service_started")
        self.assertTrue(ready)
        started = deploy_watch.watch_deploy(
            proc=Proc(exit_after=1),
            ps_fn=lambda _argv: json.dumps([
                {"ID": "c", "Service": "consumer", "State": "running", "Health": "healthy"},
                {"ID": "w", "Service": "website-db-init", "State": "exited", "ExitCode": 0},
            ]),
            timeout=5, bus=events.EventBus(persist=False, clock=clock), clock=clock, sleep=clock.sleep,
            depends={"consumer": {"website-db-init": "service_started"}, "website-db-init": {}},
        )
        self.assertEqual(started["statuses"]["website-db-init"], "Completed")
        self.assertEqual(started["exit_code"], 0)

    def test_dl13_unhealthy_running_service_is_root_cause(self):
        entries = deploy_watch._entries(
            {"rustfs": {}, "postgres": {}, "megaui-collab": {"postgres": "service_healthy"}},
            {"rustfs": "Unhealthy", "postgres": "Running/Healthy", "megaui-collab": "Running/Healthy"},
        )
        order = deploy_watch.triage(entries)
        self.assertEqual(order[0], "rustfs")
        rustfs = [item for item in entries if item["name"] == "rustfs"][0]
        self.assertTrue(rustfs["failed"])

    def test_dl13_repeated_compose_file_keeps_every_file(self):
        values, _flags = deploy_watch._parse(
            ["--compose-file", "a.yml", "--compose-file", "b.yml"],
            ("--timeout", "--interval", "--project", "--compose-file", "--depends", "--log-dir", "--secret-file"),
            ("--events",),
        )
        self.assertEqual(values["--compose-file"], ["a.yml", "b.yml"])
        prefix = deploy_watch._compose_prefix("alpha", values["--compose-file"])
        self.assertEqual(prefix, ["docker", "compose", "-p", "alpha", "-f", "a.yml", "-f", "b.yml"])

    def test_dl13_duplicate_container_id_is_refused(self):
        rows = [
            {"ID": "same", "Service": "web", "State": "running"},
            {"ID": "same", "Service": "web", "State": "exited", "ExitCode": 1},
        ]
        with self.assertRaises(ValueError):
            deploy_watch.match_container(rows, "same")
        clock = Clock()
        result = deploy_watch.watch_deploy(
            proc=Proc(exit_after=1), ps_fn=lambda _argv: json.dumps(rows), timeout=5,
            bus=events.EventBus(persist=False, clock=clock), clock=clock, sleep=clock.sleep,
            depends={"web": {}},
        )
        self.assertEqual(result["exit_code"], 1)
        self.assertTrue(result["error"])

    def test_dl13_shared_job_completion_is_order_independent(self):
        consumers = [("a", {"job": "service_started"}), ("b", {"job": "service_completed_successfully"})]
        for order in (consumers, consumers[::-1]):
            with self.subTest(first=order[0][0]):
                depends = dict(order, job={})
                condition = deploy_watch._condition_map(depends)["job"]
                status = deploy_watch.init_status("job", {"State": {"Status": "exited", "ExitCode": 0}}, condition)
                self.assertEqual(status, "Completed")
                self.assertFalse(deploy_watch._service_settled("job", "Running", depends, {"job": "Running"}))
                self.assertTrue(deploy_watch._service_settled("job", status, depends, {"job": status}))
                for name, edges in consumers:
                    self.assertFalse(deploy_watch.waiting_for(edges, {"job": status}))
                    self.assertEqual(bool(deploy_watch.waiting_for(edges, {"job": "Running"})), name == "b")

    def test_dl13_depends_on_condition_controls_completion(self):
        completed = deploy_watch.init_status(
            "custom-init", {"State": {"Status": "exited", "ExitCode": 0}},
            condition="service_completed_successfully",
        )
        running = deploy_watch.init_status(
            "custom-init", {"State": {"Status": "exited", "ExitCode": 0}},
            condition="service_started",
        )
        self.assertEqual(completed, "Completed")
        self.assertEqual(running, "Exited")
        order = deploy_watch.triage([
            {"name": "mega2", "waiting_for": "postgres", "failed": False},
            {"name": "postgres", "failed": True},
        ])
        self.assertEqual(order[0], "postgres")
