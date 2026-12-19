#!/usr/bin/env bash
# Run on a dedicated Linux Docker engine with the verified candidate and interop runner.
set -euo pipefail
cd "$(dirname "$0")/.."
exec python3 -I -u - "$@" <<'PY'
from pathlib import Path
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess as sp
import sys
import tempfile

if not __debug__:
    raise RuntimeError("assertions required")
case, = sys.argv[1:]
cases = ("live-none", "success", "stale", "init-failed", "gc", "local", "views-reentry", "restore-failed")
script = "scripts/bb_optin_run.sh"
base = "docker/docker-compose-storage-only.yml"
project = "mega2-trunk"
stack = ["compose", "-p", project, "-f", base]
label = "com.docker.compose.project"
env = {k: v for k, v in os.environ.items() if not k.startswith(("MEGA", "COMPOSE_", "BB_"))}


def modes():
    text = Path(script).read_text()
    dispatch = text[text.index("switched_args=()"):text.index('if [ "${switched_args[0]')]
    table = {
        "gc": ["MEGA2_SMOKE_ARTIFACTS_GC", "--env-file", "config/compose.env.storage-only.artifacts-gc"],
        "local": ["MEGA2_SMOKE_LOCAL_STORAGE", "--env-file", "config/compose.env.storage-only.local"],
        "views": ["MEGA2_SMOKE_VIEWS", "-f", "docker/docker-compose-storage-only.views.yml"],
        "traces": ["MEGA2_TRACES_INTEROP"],
    }
    for name, expected in table.items():
        code = 'mode=$1; CONFIG_DIR=config\n' + dispatch + 'printf "%s\\n" "$switch_var" "${switched_args[@]}"'
        assert sp.check_output(["bash", "-c", code, "_", name], text=True).splitlines() == expected
    print("PASS dispatch gc local views traces")


def docker(*args):
    result = sp.run(["docker", *args], env=env, text=True, capture_output=True, timeout=240)
    if result.returncode:
        raise RuntimeError("fixture Docker operation failed: " + args[0])
    return result.stdout.strip()


def resource(kind, ref):
    obj, = json.loads(docker(kind, "inspect", ref))
    assert obj["Name" if kind == "volume" else "Id"] == ref
    labels = obj["Config"]["Labels"] if kind == "container" else obj["Labels"]
    assert labels[label] == project
    return obj


def owned(kind):
    flags = ["-a", "--no-trunc"] if kind == "container" else ["--no-trunc"] if kind == "network" else []
    return docker(kind, "ls", *flags, "-q", "--filter", "label=" + label + "=" + project).splitlines()


def empty():
    for kind in ("container", "network", "volume"):
        flags = ["-a"] if kind == "container" else []
        assert not owned(kind)
        assert not docker(kind, "ls", *flags, "-q", "--filter", "name=^/?" + project + "[-_]")


def cleanup():
    for kind in ("container", "network", "volume"):
        for ref in owned(kind):
            obj = resource(kind, ref)
            if kind == "container":
                assert obj["Config"]["Labels"]["com.docker.compose.service"] in services
                assert obj["Image"] in images
                docker("rm", "-fv", ref)
            else:
                assert obj["Name"] in names
                docker(kind, "rm", ref)
    empty()
    print("cleanup verified")


def health(default=True):
    ref = docker(*stack, "ps", "-aq", "mega2")
    obj = resource("container", ref)
    assert obj["Image"] == image
    if not default:
        assert not obj["State"]["Running"]
        return
    assert obj["State"]["Health"]["Status"] == "healthy"
    assert obj["Config"]["Labels"]["com.docker.compose.config-hash"] == app_hash
    assert docker("exec", ref, "sha256sum", "/etc/mega2/config.toml").split()[0] == hashes[0]
    assert json_mode(ref) == "token"


def json_mode(ref):
    value = docker("exec", ref, "grep", "^push_auth =", "/etc/mega2/config.toml")
    return value.split('"')[1]


def fixture():
    global images, names, services, app_hash
    assert docker("info", "--format", "{{.OSType}}") == "linux"
    assert docker("image", "inspect", os.environ["KRD32_TAG"], "-f", "{{.Id}}") == image
    runner = docker("image", "inspect", os.environ.get("KRD60_RUNNER_ID", "mega2-interop-smoke:local"),
                    "-f", "{{.Id}}")
    extra = root / "runner.yml"
    extra.write_text(f"""services:
  interop-smoke:
    image: {runner}
    pull_policy: never
    volumes: !override
      - ./../scripts:/repo/scripts:ro
      - {json.dumps(str(root / "work") + ':/work')}
""")
    stack_all = [*stack, "-f", str(extra), "--profile", "upgrade", "--profile", "interop"]
    config = json.loads(docker(*stack_all, "config", "--format", "json"))
    services = config["services"]
    assert config["name"] == project and services["mega2"]["image"] == image
    names = {v["name"] for v in config["volumes"].values()} | {project + "_default"}
    images = {docker("image", "inspect", v["image"], "-f", "{{.Id}}") for v in services.values()}
    assert all(name.startswith(project + "_") for name in names)
    empty()
    ports = {int(p["published"]) for v in services.values() for p in v.get("ports", [])}
    assert ports == {9000, 2222, 25432, 26379, 29000, 29001}
    for port in ports:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", port))
        assert not docker("ps", "-q", "--filter", "publish=" + str(port))
    app_hash = docker(*stack, "config", "--hash", "mega2").split()[1]
    assert app_hash == docker(*stack, "-f", "docker/docker-compose-storage-only.auth-none.yml",
                              "config", "--hash", "mega2").split()[1]
    assert hashes[0] != hashes[1]
    print("verified exclusive ports, project, distinct profiles and equal application hash")
    try:
        docker(*stack, "up", "-d", "--wait", "--pull", "never", "postgres", "redis", "rustfs-init")
        for task in ("data-migrate", "private-init", "private-check", "snowflake-cutover"):
            ref = docker(*stack, "--profile", "upgrade", "run", "-d", "--no-deps", "--pull", "never", "mega2-" + task)
            assert resource("container", ref)["Image"] == image
            assert docker("wait", ref) == "0", task
            docker("rm", "-v", ref)
        docker(*stack, "up", "-d", "--wait", "--no-deps", "--no-build", "--pull", "never", "mega2")
        health()
        docker(*stack_all, "up", "-d", "--wait", "--no-deps", "--no-build", "--pull", "never", "interop-smoke")
        print("candidate and interop ready")
        for name in (cases if case == "redaction" else [case]):
            exercise(name)
    finally:
        cleanup()


def exercise(name):
    events = root / "events"
    events.write_text("")
    log = root / (name + ".log")
    canary = "krd60-" + secrets.token_hex(16)
    opts = dict(env, LOG_CANARY=canary, PATH=str(root) + os.pathsep + env["PATH"], ENGINE=shutil.which("docker"),
                EVENTS=str(events), TEST_CASE=name)
    if name == "stale":
        opts["MEGA2_OPTIN_FAULT_SWITCH"] = "stale"
    if name == "restore-failed":
        opts["MEGA2_OPTIN_FAULT_RESTORE"] = "stale"
    success = "ART anonymous write (none)"
    mode = {"views-reentry": "views", "gc": "gc", "local": "local"}.get(name, "none")
    args = ["none", "artifacts_smoke_storage_only.sh", success] if name == "success" else ["--selftest", mode]
    if name == "live-none":
        job = docker(*stack, "--profile", "upgrade", "run", "-d", "--no-deps", "--pull", "never",
                     "--entrypoint", "sleep", "mega2-private-check", "120")
        assert resource("container", job)["Image"] == image
        blocked = sp.run([script, *args, str(log)], text=True, env=opts, stdout=sp.PIPE, stderr=sp.STDOUT)
        assert blocked.returncode == 2 and "active one-off jobs" in blocked.stdout
        assert not events.read_text()
        health()
        docker("rm", "-fv", job)
        print("PASS active job refused before stop")
    for iteration in range(2 if mode == "views" else 1):
        result = sp.run([script, *args, str(log)], text=True, env=opts, stdout=sp.PIPE, stderr=sp.STDOUT)
        record = log.read_text()
        assert log.stat().st_mode & 0o777 == 0o600
        assert all(secret not in result.stdout + record for secret in (token.read_text().strip(), canary, app_hash, *hashes))
        assert result.returncode == (0 if name == "success" else 3 if name == "restore-failed" else 1), (
            name, result.returncode, [v for v in result.stdout.splitlines() if v.startswith("bb-optin:")][-5:])
        trace = events.read_text().splitlines()
        if name in ("stale", "init-failed"):
            assert "switch verification failed" in record and "case-ran" not in record and "case" not in trace
            if name == "init-failed":
                assert trace == ["stop", "init", "stop", "init", "check", "check", "start"], trace
            else:
                assert trace == ["stop", "init", "check", "check", "start"], trace
        elif name == "success":
            assert "PASS: " + success in record
        else:
            assert "bb-optin-selftest-case-ran" in record
        assert ("default profile digest verified" in record) == (name != "restore-failed")
        health(name != "restore-failed")
        if mode == "views":
            current = docker(*stack, "exec", "-T", "redis", "redis-cli", "-n", "1", "--raw",
                             "HGET", "mega2:snowflake:hwm:v2", "generation")
            assert re.fullmatch("[0-9a-f-]{36}", current)
            if iteration:
                assert current != previous
                docker(*stack, "exec", "-T", "mega2", "sh", "-ec",
                       'cd /var/lib/mega2; set -- hp25-views.retired-*; test "$#" = 1; '
                       'test "$(stat -c %u "$1")" = 10001; test -s "$1/vault/core_key.json"')
            previous = current
        print("PASS", name, "exit", result.returncode, "redaction verified")


def interrupted(*_):
    raise KeyboardInterrupt


if case == "modes":
    modes()
    sys.exit(0)
assert case in (*cases, "redaction")
for sig in (signal.SIGTERM, signal.SIGHUP):
    signal.signal(sig, interrupted)
image = os.environ["KRD32_IMAGE_ID"]
hashes = [hashlib.sha256(Path("config/config-storage-only" + suffix + ".toml").read_bytes()).hexdigest()
          for suffix in ("", ".none")]
with tempfile.TemporaryDirectory() as directory:
    root = Path(directory).resolve()
    (root / "work").mkdir()
    token = root / "token"
    token.touch(mode=0o600)
    token.write_text(secrets.token_hex(32) + "\n")
    wrapper = root / "docker"
    wrapper.write_text(r"""#!/usr/bin/env bash
set -eu
case " $* " in
  *" stop mega2 "*) echo stop >>"$EVENTS" ;;
  *" mega2-private-init "*)
    echo init >>"$EVENTS"
    echo "$LOG_CANARY" >&2
    if [[ "$TEST_CASE" == init-failed && "$*" == *"auth-none.yml"* ]]; then exit 1; fi ;;
  *" mega2-private-check "*) echo check >>"$EVENTS" ;;
  *" --force-recreate mega2 "*) echo start >>"$EVENTS" ;;
  *" exec "*" interop-smoke "*) echo case >>"$EVENTS"; echo "$LOG_CANARY" >&2 ;;
esac
exec "$ENGINE" "$@"
""")
    wrapper.chmod(0o700)
    env.update(MEGA2_IMAGE=image, MEGA2_PULL_POLICY="never", MEGA2_PUSH_TOKEN_FILE=str(token),
               MEGA2_IT_INTEROP_WORKDIR=str(root / "work"), MEGA2_PRIVATE_REVISION=secrets.token_hex(12))
    lock = Path(tempfile.gettempdir()) / "mega2-trunk-k8s-bb-optin.lock"
    lock.mkdir(mode=0o700)
    try:
        assert not (lock.parent / "mega2-trunk-optin.lock").exists()
        fixture()
    finally:
        lock.rmdir()
PY

