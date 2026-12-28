#!/usr/bin/env bash
# Run after sourcing .env.test. All writable services and endpoints are private to this run.
set -euo pipefail
cd "$(dirname "$0")/.."
python3 -I -u - "$@" <<'PY'
from contextlib import ExitStack
from http.client import HTTPConnection, HTTPException
from pathlib import Path
import hashlib
import json
import os
import re
import secrets
import signal
import socket
import sys
import subprocess as sp
import tempfile
import time
import uuid

if not __debug__:
    raise RuntimeError("assertions required")
EPOCH = 1582136402000
HWM = "mega2:snowflake:hwm:v2"
SLOT = "mega2:snowflake:worker:48"
CONFIRM = ["migrate", "--confirm-snowflake-cutover"]
CASE = "k8s_readiness_snowflake_init_cutover_recovery"
LABEL = "mega2.test.redis-persistence"
SETTINGS = {"appendonly": "yes", "appendfsync": "always", "maxmemory-policy": "noeviction"}


def docker(*args, **kw):
    return sp.check_output(["docker", *args], text=True, timeout=120, **kw).strip()


def wait_for(check, limit=60):
    deadline = time.monotonic() + limit
    while not check():
        if time.monotonic() > deadline:
            raise RuntimeError("timeout in " + check.__name__)
        time.sleep(0.25)


def pairs(values):
    it = iter(values.splitlines())
    return dict(zip(it, it))


def binaries():
    # Reuse the integration test's fresh-process, single-ID probe.
    artifacts = sp.check_output(["cargo", "test", "--test", "integration_k8s_readiness",
                                 "--no-run", "--message-format=json"], text=True)
    paths = {o["target"]["name"]: o["executable"] for o in map(json.loads, artifacts.splitlines())
             if o.get("executable")}
    return paths["mega2"], paths["integration_k8s_readiness"]


class Sandbox:
    def __init__(self, stack):
        self.stack = stack
        self.owner = "krd58-" + secrets.token_hex(16)
        self.label = LABEL + "=" + self.owner
        self.network = self.create("network", "net")
        self.volume = self.create("volume", "redis-data")

    def create(self, kind, suffix, *args):
        name = self.owner + "-" + suffix
        options = ["-a"] if kind == "container" else []
        fmt = "{{.Names}}" if kind == "container" else "{{.Name}}"
        assert name not in docker(kind, "ls", *options, "--format", fmt).splitlines()
        cmd = [kind, "create", "--label", self.label]
        if kind == "container":
            cmd.extend(["--name", name, "--network", self.network, *args])
        else:
            cmd.append(name)
        ref = docker(*cmd)
        self.stack.callback(self.remove, kind, ref)
        self.owned(kind, ref)
        return ref

    def owned(self, kind, ref):
        obj, = json.loads(docker(kind, "inspect", ref))
        assert obj["Name" if kind == "volume" else "Id"] == ref
        labels = obj["Config"]["Labels"] if kind == "container" else obj["Labels"]
        assert labels[LABEL] == self.owner
        return obj

    def remove(self, kind, ref):
        obj = self.owned(kind, ref)
        if kind == "container" and obj["State"]["Running"]:
            docker("stop", "-t", "30", ref)
        docker(kind, "rm", ref)

    def start(self, name, vol, target, port, *cmd):
        self.owned("volume", vol)
        ref = self.create("container", name, "-v", vol + ":" + target,
                          "-p", "127.0.0.1::" + str(port), *cmd)
        docker("start", ref)
        return ref

    def port(self, ref, port):
        binding, = self.owned("container", ref)["NetworkSettings"]["Ports"][str(port) + "/tcp"]
        assert binding["HostIp"] == "127.0.0.1"
        return binding["HostPort"]

    def check_empty(self):
        for kind in ("container", "network", "volume"):
            opts = ["-a"] if kind == "container" else []
            assert not docker(kind, "ls", *opts, "-q", "--filter", "label=" + self.label)


def exercise(box, root, config, mega2, probe, expected_volume):
    service = config["services"]["redis"]
    mount, = service["volumes"]
    assert mount["type"] == "volume" and mount["target"] == "/data"
    assert mount["source"] == expected_volume and mount["source"] in config["volumes"]
    if expected_volume == "mega2-trunk-redis":
        port_binding, = service["ports"]
        assert (port_binding["host_ip"], str(port_binding["published"]), port_binding["target"]) == (
            "127.0.0.1", "26379", 6379)
    assert not mount.get("read_only") and not service.get("entrypoint")
    command = service["command"]
    assert isinstance(command, list) and command
    image = service["image"]
    marker = secrets.token_hex(12)
    sentinel = "test:persistence:" + marker

    def redis(*args):
        return docker("exec", server, "redis-cli", "-e", "--raw", *args)

    def ready():
        try:
            return redis("PING") == "PONG"
        except sp.CalledProcessError:
            return False

    def info(section):
        return dict(row.split(":", 1) for row in redis("INFO", section).splitlines() if ":" in row)

    def rewritten():
        state = info("persistence")
        return (state["aof_enabled"] == "1" and int(state["aof_rewrites"]) > 0
                and state["aof_rewrite_in_progress"] == state["aof_rewrite_scheduled"] == "0"
                and state["aof_last_bgrewrite_status"] == state["aof_last_write_status"] == "ok")

    def backup(filename):
        src = "/data/" + filename
        expected = docker("exec", server, "sha256sum", src).split()[0]
        dst = root / Path(filename).name
        docker("cp", server + ":" + src, str(dst))
        assert hashlib.sha256(dst.read_bytes()).hexdigest() == expected

    def settings():
        assert pairs(redis("CONFIG", "GET", *SETTINGS)) == SETTINGS
        assert redis("GET", sentinel) == marker

    # First prove the original RDB cannot be shadowed by a new empty AOF.
    server = box.start("rdb", box.volume, "/data", 6379, image, "redis-server", "--appendonly", "no")
    wait_for(ready)
    assert redis("SET", sentinel, marker) == "OK" and redis("SAVE") == "OK"
    docker("exec", server, "redis-check-rdb", "dump.rdb")
    backup("dump.rdb")
    docker("stop", server)
    blocked = box.start("unconverted", box.volume, "/data", 6379, image, *command)
    assert docker("wait", blocked) == "1"
    assert "AOF manifest missing" in docker("logs", blocked, stderr=sp.STDOUT)
    docker("start", server)
    wait_for(ready)
    assert redis("GET", sentinel) == marker and info("persistence")["aof_enabled"] == "0"
    assert redis("CONFIG", "SET", "appendfsync", "always", "maxmemory-policy", "noeviction") == "OK"
    assert redis("CONFIG", "SET", "appendonly", "yes") == "OK"
    wait_for(rewritten)
    settings()
    manifest = "appendonlydir/appendonly.aof.manifest"
    docker("exec", server, "redis-check-aof", manifest)
    backup(manifest)
    for record in (root / "appendonly.aof.manifest").read_text().splitlines():
        filename = record.split()[1]
        assert re.fullmatch(r"appendonly\.aof\.\d+\.(base\.rdb|incr\.aof)", filename)
        backup("appendonlydir/" + filename)
    docker("stop", server)

    server = box.start("aof", box.volume, "/data", 6379, image, *command)
    wait_for(ready)
    settings()
    port = box.port(server, 6379)
    # Time a synchronous write round trip without docker exec startup overhead.
    with socket.create_connection(("127.0.0.1", int(port)), 5) as sock:
        start = time.monotonic()
        sock.sendall(b"SET test:fsync 1\r\n")
        assert sock.makefile("rb").readline() == b"+OK\r\n"
        print("AOF always SET round trip ms", round((time.monotonic() - start) * 1000, 2))

    password = secrets.token_hex(16)
    os.environ["POSTGRES_PASSWORD"] = password
    pg = box.start("pg", box.create("volume", "pg-data"), "/var/lib/postgresql", 5432,
                   "-e", "POSTGRES_PASSWORD", config["services"]["postgres"]["image"])
    del os.environ["POSTGRES_PASSWORD"]
    def pg_ready():
        return sp.call(["docker", "exec", pg, "pg_isready", "-h", "127.0.0.1", "-U", "postgres"],
                       stdout=sp.DEVNULL, timeout=10) == 0
    wait_for(pg_ready)
    db = "postgres://postgres:" + password + "@127.0.0.1:" + box.port(pg, 5432) + "/postgres"
    env = dict(PATH=os.environ["PATH"], HOME=str(root), MEGA_BASE_DIR=str(root / "base"),
               MEGA_CACHE_DIR=str(root / "cache"), MEGA_DATABASE__DB_TYPE="postgres",
               MEGA_DATABASE__MAX_CONNECTION="4", MEGA_DATABASE__MIN_CONNECTION="1",
               MEGA_DATABASE__CONNECT_TIMEOUT="60", MEGA_DATABASE__ACQUIRE_TIMEOUT="60",
               MEGA_DATABASE__DB_URL=db, MEGA_REDIS__URL="redis://127.0.0.1:" + port,
               MEGA_ID_GENERATOR_WORKER_ID="48", MEGA_SNOWFLAKE_REQUIRE_V2_CUTOVER="true",
               MEGA_OBJECT_STORAGE__STORAGE_TYPE="local", MEGA_OBJECT_STORAGE__LOCAL__ROOT_DIR=str(root / "objects"),
               MEGA_CEDAR__ENFORCEMENT="off", MEGA_MONOREPO__PUSH_POLICY="trunk",
               MEGA_MONOREPO__OBJECT_FORMAT="sha1", MEGA_VIEWS__ENABLED="true",
               MEGA_GIT__PUSH_AUTH="none", MEGA_GIT__SSH_RECEIVE_PACK="false",
               MEGA_LOG__PRINT_STD="true", MEGA_LOG__WITH_ANSI="false")
    cli = [mega2, "--config", str(Path("config/config-review.toml").resolve()), "service"]

    def run(args, error=None):
        print("Running", args[0], error or "expect success")
        result = sp.run(cli + args, cwd=root, env=env, stdout=sp.PIPE, stderr=sp.STDOUT, timeout=180)
        assert result.returncode == (1 if error else 0), (args[0], result.returncode)
        if error:
            assert error.encode() in result.stdout, error
        return result.stdout

    def state():
        return pairs(redis("HGETALL", HWM))

    def issue(bound):
        result = sp.run([probe, "--exact", CASE], cwd=root, env=dict(env, MEGA2_TEST_FIRST_AFTER=str(bound)),
                        stdout=sp.PIPE, stderr=sp.STDOUT, timeout=90)
        assert result.returncode == 0 and b"1 passed; 0 failed" in result.stdout
        assert int(state()["48"]) + EPOCH > bound and redis("EXISTS", SLOT) == "0"

    def confirm(*args):
        receipt = run(CONFIRM + list(args))
        generation = state()["generation"]
        uuid.UUID(generation)
        assert ("snowflake_generation=" + generation).encode() in receipt
        assert state()["run_id"] == info("server")["run_id"]
        return generation

    old = confirm()
    issue(EPOCH)
    run(["init", "--yes", "--commit-time", "1710000000"])
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        listen = str(sock.getsockname()[1])
    since = time.monotonic()
    child = sp.Popen(cli + ["http", "--host", "127.0.0.1", "-p", listen], cwd=root, env=env,
                     stdout=sp.DEVNULL, stderr=sp.STDOUT)
    try:
        def app_ready():
            assert child.poll() is None, ("HTTP exit", child.returncode, "elapsed s", round(time.monotonic() - since, 2))
            client = HTTPConnection("127.0.0.1", int(listen), timeout=2)
            try:
                client.request("GET", "/readyz")
                response = client.getresponse()
                response.read()
                return response.status == 200
            except (OSError, HTTPException):
                return False
            finally:
                client.close()

        wait_for(app_ready, 120)
        assert redis("EXISTS", SLOT) == "1"
        high = state()["48"]
        assert redis("CONFIG", "RESETSTAT") == "OK"
        renewal = time.monotonic()
        wait_for(lambda: int(state()["48"]) > int(high), 25)
        print("Renewal observed after seconds", round(time.monotonic() - renewal, 2))
        assert "cmdstat_pexpire" in info("commandstats")
        print("Renewal window EVAL", info("commandstats")["cmdstat_eval"])
        # The write can be visible before the HTTP process receives the renewal reply.
        wait_for(app_ready)
    finally:
        if child.poll() is None:
            child.terminate()
        try:
            child.wait(60)
        except sp.TimeoutExpired:
            child.kill()
            child.wait()
            raise
    assert child.returncode == 0, ("HTTP shutdown", child.returncode)
    assert redis("EXISTS", SLOT) == "0", "lease retained after shutdown"
    before = state()
    bound = EPOCH + max(int(before[str(i)]) for i in range(64))
    print("generation", old, "run_id", before["run_id"], "through", bound)
    docker("restart", server)
    wait_for(ready)
    env["MEGA_REDIS__URL"] = "redis://127.0.0.1:" + box.port(server, 6379)
    settings()
    assert state() == before and info("server")["run_id"] != before["run_id"]
    run(["http", "--host", "127.0.0.1", "-p", listen], "generation_mismatch")
    run(CONFIRM, "snowflake_history_bound_required")
    assert state() == before and redis("EXISTS", SLOT) == "0"
    wait_for(lambda: min(int(time.time() * 1000), int(redis("TIME").splitlines()[0]) * 1000) > bound)
    new = confirm("--recover-snowflake-through", str(bound))
    restored = state()
    assert new != old and all(int(restored[str(i)]) + EPOCH == bound for i in range(64))
    issue(bound)
    settings()
    print("recovered", new, "run_id", state()["run_id"], "issued beyond", bound)


def interrupted(*_):
    raise KeyboardInterrupt


for sig in (signal.SIGTERM, signal.SIGHUP):
    signal.signal(sig, interrupted)
if sys.argv[1:] == ["--legacy-bridge"]:
    files = ["docker/docker-compose-storage-only.yml"]
    volume = "mega2-trunk-redis"
elif len(sys.argv) == 1:
    files = [f"{platform}-{mode}-compose.yml" for platform in ("linux", "macos-orbstack")
             for mode in ("megaui", "storage-only")]
    volume = "mega2-redis"
else:
    sys.exit("usage: k8s_redis_persistence.sh [--legacy-bridge]")

mega2, probe = binaries()
for filename in files:
    config = json.loads(docker("compose", "-f", filename, "config", "--format", "json"))
    print("Testing", filename)
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
        box = Sandbox(stack)
        exercise(box, Path(tmp), config, mega2, probe, volume)
    box.check_empty()
    print("PASS", filename, "cleanup verified")
PY
