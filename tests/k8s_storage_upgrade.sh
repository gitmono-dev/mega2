#!/usr/bin/env bash
# Disposable bridge upgrade. Requires the verified KRD32 image and the old release.
set -euo pipefail
cd "$(dirname "$0")/.."
exec python3 -I -u - <<'PY'
from http.client import HTTPConnection
from pathlib import Path
import hashlib
import json
import os
import re
import secrets
import signal
import subprocess as sp
import tempfile
import time

if not __debug__:
    raise RuntimeError("assertions required")

image = os.environ["KRD32_IMAGE_ID"]
tag = os.environ["KRD32_TAG"]
previous = "docker.io/genedna/mega2@sha256:a4fd7f812d1c6d388df7b82271ff4b0dad61814df24254beab24e6439b82525f"
base = "docker/docker-compose-storage-only"
project_label = "com.docker.compose.project"
cutover = "mega2-snowflake-cutover"
migration = "mega2-data-migrate"
init = "mega2-private-init"
check = "mega2-private-check"
env = {k: v for k, v in os.environ.items() if not k.startswith(("COMPOSE_", "MEGA"))}
env.update(MEGA2_IMAGE=image, MEGA2_PULL_POLICY="never")


def docker(*args):
    result = sp.run(["docker", *args], env=env, text=True, capture_output=True, timeout=420)
    assert all(value not in result.stdout + result.stderr for value in tokens)
    if result.returncode:
        raise RuntimeError("Docker operation failed: " + args[0] + " " + result.stderr[-500:])
    return result.stdout.strip()


def inspect(kind, ref):
    item, = json.loads(docker(kind, "inspect", ref))
    return item


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def owned(kind):
    flags = ["-a", "--no-trunc"] if kind == "container" else ["--no-trunc"] if kind == "network" else []
    return docker(kind, "ls", "-q", *flags, "--filter", "label=" + project_label + "=" + project).splitlines()


def verify(kind, ref):
    obj = inspect(kind, ref)
    assert obj["Name" if kind == "volume" else "Id"] == ref
    labels = obj["Config"]["Labels"] if kind == "container" else obj["Labels"]
    assert labels[project_label] == project
    return obj


def empty():
    for kind in ("container", "network", "volume"):
        opts = ["-a"] if kind == "container" else []
        assert not owned(kind) and not docker(kind, "ls", *opts, "-q", "--filter", "name=" + project)


def cleanup():
    for kind in ("container", "network", "volume"):
        for ref in owned(kind):
            verify(kind, ref)
            if kind == "container":
                docker("rm", "-fv", ref)
            else:
                docker(kind, "rm", ref)
    empty()
    print(mode, "cleanup verified")


def compose(*args):
    return docker(*stack, *args)


def service(name):
    ref = compose("ps", "-aq", name)
    assert re.fullmatch("[a-f0-9]{64}", ref), name
    obj = verify("container", ref)
    assert obj["Config"]["Labels"]["com.docker.compose.service"] == name
    return obj


def run_job(name, *args, reject=False):
    ref = compose("run", "-d", "--no-deps", "--pull", "never", name, *args)
    obj = verify("container", ref)
    assert obj["Image"] == image and obj["Config"]["Labels"]["com.docker.compose.service"] == name
    assert obj["Config"]["User"] == ("0:0" if name in (migration, init) else "10001:10001")
    network = project + "_default" if name in (cutover, "mega2") else "none"
    assert obj["HostConfig"]["NetworkMode"] == network
    code = docker("wait", ref)
    assert not verify("container", ref)["State"]["OOMKilled"]
    output = docker("logs", ref)
    docker("rm", "-v", ref)
    assert code == ("1" if reject else "0"), (name, code)
    print(name, image, "refused" if reject else "OK")
    return output


def helper(volume, script):
    verify("volume", volume)
    return docker("run", "--rm", "--network", "none", "--pull", "never", "--user", "0:0",
                  "--label", project_label + "=" + project, "--entrypoint", "sh",
                  "--mount", "type=volume,source=" + volume + ",target=/test", image, "-ec", "cd /test; " + script)


def render():
    config = json.loads(compose("config", "--format", "json"))
    assert config["name"] == project
    services = config["services"]
    app = services["mega2"]
    for name in ("mega2", cutover, init, check, migration):
        spec = services[name]
        assert spec["image"] == image and spec["pull_policy"] == "never"
        assert spec["user"] == ("0:0" if name in (init, migration) else "10001:10001")
    for key in ("environment", "networks", "volumes"):
        assert services[cutover][key] == app[key]
    assert list(app["networks"]) == ["default"] and config["networks"]["default"]["name"] == project + "_default"
    settings = app["environment"]
    assert settings["MEGA_DATABASE__DB_URL"].endswith("@postgres:5432/" + database)
    assert settings["MEGA_REDIS__URL"] == "redis://redis:6379" + ("/1" if dbnum else "")
    assert settings["MEGA_SNOWFLAKE_DOMAIN"] == project
    for name in ("mega2", cutover, check):
        mounts = {v["target"]: v for v in services[name]["volumes"]}
        assert all(v["type"] == "volume" for v in mounts.values())
        for target, key in (("/etc/mega2", "config"), ("/run/secrets", "secrets")):
            v = mounts[target]
            assert v["source"] == "mega2-trunk-" + key and v["read_only"] and v["volume"]["nocopy"]
            assert config["volumes"][v["source"]]["name"] == private(key)
    inputs = {v["target"]: v for v in services[init]["volumes"] if v["type"] == "bind"}
    assert set(inputs) == {"/source/profile", "/source/token"} and all(v["read_only"] for v in inputs.values())
    assert inputs["/source/profile"]["source"] == str(profile) and inputs["/source/token"]["source"] == str(token)
    assert config["volumes"]["mega2-trunk-redis"]["name"] == project + "_mega2-trunk-redis"
    for name, spec in services.items():
        for port in spec.get("ports", []):
            assert name == "mega2" and port["host_ip"] == "127.0.0.1" and not port.get("published")
    print(mode, "render verified", env["MEGA2_PRIVATE_REVISION"])


def private(key):
    return project + "_mega2-trunk-" + key + "-" + env["MEGA2_PRIVATE_REVISION"]


def deploy_files(revision):
    env["MEGA2_PRIVATE_REVISION"] = revision
    render()
    before = digest(token), digest(profile)
    run_job(init)
    run_job(check)
    assert token.stat().st_mode & 0o777 == 0o600 and before == (digest(token), digest(profile))
    for key, name, path in (("config", "config.toml", profile), ("secrets", "mega2-push-token", token)):
        assert helper(private(key), "sha256sum " + name).split()[0] == digest(path)


def get(path, body=None):
    conn = HTTPConnection("127.0.0.1", int(endpoint.rsplit(":", 1)[1]), timeout=12)
    headers = {"Content-Type": "application/json"}
    if mode != "auth-none" and path != "/readyz":
        headers["Authorization"] = "Bearer " + token.read_text().strip()
    try:
        conn.request("POST" if body else "GET", path, json.dumps(body) if body else None, headers)
        response = conn.getresponse()
        assert response.status == 200, (path, response.status)
        return response.read()
    finally:
        conn.close()


def start():
    global endpoint
    compose("up", "-d", "--wait", "--no-build", "--pull", "never", "--no-deps", "--force-recreate", "mega2")
    app = service("mega2")
    assert app["Image"] == image and app["Config"]["User"] == "10001:10001"
    assert docker("exec", app["Id"], "id", "-u") == "10001"
    port, = app["NetworkSettings"]["Ports"]["8000/tcp"]
    assert port["HostIp"] == "127.0.0.1"
    endpoint = "http://127.0.0.1:" + port["HostPort"]
    get("/readyz")
    assert docker("exec", app["Id"], "sha256sum", "/run/secrets/mega2-push-token").split()[0] == digest(token)
    result = json.loads(get("/api/v1/blob?path=/project/retained.txt"))
    assert result["req_result"] is True and result["data"] == content
    print(mode, image, "non-root ready and readback verified")


def stop():
    compose("stop", "mega2")
    assert not service("mega2")["State"]["Running"]
    wait_for(lambda: not redis("--scan", "--pattern", "mega2:snowflake:worker:*"))


def wait_for(check):
    for _ in range(120):
        if check():
            return
        time.sleep(0.5)
    raise RuntimeError("timed out")


def redis(*args):
    return docker("exec", rd, "redis-cli", "-n", str(dbnum), "--raw", *args)


def query(sql):
    return docker("exec", pg, "psql", "-XAt", "-U", "mega2", "-d", database, "-v", "ON_ERROR_STOP=1", "-c", sql)


def recover():
    def clocks():
        return (time.time_ns() // 1_000_000, int(redis("TIME").splitlines()[0]) * 1000,
                int(query("SELECT floor(extract(epoch FROM clock_timestamp())*1000)::bigint")),
                int(helper(data, "date +%s")) * 1000)
    # Only this disposable project's fenced app issued IDs. Include every persisted worker.
    hwm = "mega2:snowflake:hwm:v2"
    fields = iter(redis("HGETALL", hwm).splitlines())
    history = [int(value) + 1582136402000 for k, value in zip(fields, fields) if k.isdecimal()]
    history.append((int(query("SELECT max(id) FROM mega_commit")) >> 14) + 1582136402000)
    bound = max(*history, *clocks()) + 3000
    wait_for(lambda: min(clocks()) > bound)
    receipt = run_job(cutover, "service", "migrate", "--confirm-snowflake-cutover",
                      "--recover-snowflake-through", str(bound))
    generation = redis("HGET", hwm, "generation")
    assert re.search(r"^snowflake_db_id=[0-9a-f]+ snowflake_generation=" + re.escape(generation) + "$", receipt, re.M)
    assert re.fullmatch("[0-9a-f-]{36}", generation)
    return generation


def exercise():
    global pg, rd, endpoint
    assert inspect("image", tag)["Id"] == image == inspect("image", image)["Id"]
    old_id = inspect("image", previous)["Id"]
    render()
    compose("up", "-d", "--wait", "--pull", "never", "postgres", "redis", "rustfs-init")
    pg, rd = service("postgres")["Id"], service("redis")["Id"]
    for name in ("postgres", "redis", "rustfs"):
        obj = service(name)
        assert list(obj["NetworkSettings"]["Networks"]) == [project + "_default"]
        assert not any(obj["NetworkSettings"]["Ports"].values())
        for mount in obj["Mounts"]:
            if mount["Type"] == "volume":
                verify("volume", mount["Name"])
    if dbnum:
        docker("exec", pg, "createdb", "-U", "mega2", database)
    assert query("SELECT current_database()") == database
    assert redis("DBSIZE") == "0"
    for key, value in (("appendonly", "yes"), ("appendfsync", "always"), ("maxmemory-policy", "noeviction")):
        assert redis("CONFIG", "GET", key).splitlines() == [key, value]
    legacy = root / "legacy.yml"
    # Reproduce the previous views container's non-persistent base directory.
    legacy_env = "    environment: {MEGA_BASE_DIR: /tmp/mega2-hp25-views}\n" if dbnum else ""
    legacy.write_text(f"""services:
  mega2:
{legacy_env}    image: {previous}
    user: "0:0"
    entrypoint: ["/usr/local/bin/mega2"]
    volumes: !override
      - {json.dumps(str(profile) + ':/etc/mega2/config.toml:ro')}
      - {json.dumps(str(token) + ':/run/secrets/mega2-push-token:ro')}
      - mega2-trunk-data:/var/lib/mega2
""")
    compose("-f", str(legacy), "up", "-d", "--wait", "--no-build", "--no-deps", "--pull", "never", "mega2")
    app = service("mega2")
    assert app["Image"] == old_id and docker("exec", app["Id"], "id", "-u") == "0"
    port, = app["NetworkSettings"]["Ports"]["8000/tcp"]
    assert port["HostIp"] == "127.0.0.1"
    endpoint = "http://127.0.0.1:" + port["HostPort"]
    result = json.loads(get("/api/v1/create-entry", {"path": "/project", "name": "retained.txt",
                        "is_directory": False, "content": content, "skip_build": True}))
    assert result["req_result"] is True
    stop()
    print(mode, "v0.45.12 write verified and stopped")
    if dbnum:
        # The old views key belongs to the stopped container. Copy before recreation.
        verify("volume", data)
        backup = sp.check_output(["docker", "cp", app["Id"] + ":/tmp/mega2-hp25-views/.", "-"],
                                 env=env, timeout=120)
        sp.run(["docker", "run", "--rm", "-i", "--network", "none", "--pull", "never",
                "--label", project_label + "=" + project, "--user", "0:0", "--entrypoint", "sh",
                "-v", data + ":/data", image, "-ec",
                "mkdir -m 700 /data/hp25-views; tar -xf - -C /data/hp25-views; "
                "test -s /data/hp25-views/vault/core_key.json"], env=env, input=backup, check=True, timeout=120)
        del backup
        print("Stopped views data imported before replacement")
    helper(data, "touch keep owned; chown 21001:21002 keep; test $(stat -c %u owned) = 0")
    for _ in range(2):
        run_job(migration)
        assert helper(data, "stat -c %u:%g keep owned .").splitlines() == ["21001:21002", "10001:10001", "10001:10001"]
        assert not helper(data, "find . -uid 0 -print -quit")
    deploy_files("first")
    first = recover()
    start()
    stop()
    prior = token.read_bytes()
    token.write_text(tokens[1] + "\n")
    deploy_files("second")
    helper(private("secrets"), "chown 0:0 mega2-push-token")
    run_job(check, reject=True)
    run_job("mega2", reject=True)
    deploy_files("second")
    start()
    stop()
    token.write_bytes(prior)
    env["MEGA2_PRIVATE_REVISION"] = "first"
    run_job(check)
    start()
    stop()
    print(mode, "rotation, wrong-owner refusal and rollback verified")
    volume = project + "_mega2-trunk-redis"
    verify("volume", volume)
    before = redis("INFO", "server")
    docker("restart", rd)
    wait_for(lambda: verify("container", rd)["State"]["Health"]["Status"] == "healthy")
    assert service("redis")["Id"] == rd and service("postgres")["Id"] == pg
    assert any(m.get("Name") == volume and m["Destination"] == "/data" for m in service("redis")["Mounts"])
    assert re.search(r"^run_id:(.+)$", before, re.M)[1] != re.search(r"^run_id:(.+)$", redis("INFO", "server"), re.M)[1]
    assert redis("HGET", "mega2:snowflake:hwm:v2", "generation") == first
    assert recover() != first
    start()
    print(mode, "PASS same-volume Redis restart and recovery")


def interrupted(*_):
    raise KeyboardInterrupt


for sig in (signal.SIGTERM, signal.SIGHUP):
    signal.signal(sig, interrupted)
for mode in ("base", "auth-none", "views"):
    project = "krd54-" + secrets.token_hex(16)
    data = project + "_mega2-trunk-data"
    content = "legacy-" + secrets.token_hex(8)
    dbnum = int(mode == "views")
    database = "mega2_hp25_views" if dbnum else "mega2"
    profile = Path("config/config-storage-only" + (".none" if mode == "auth-none" else "") + ".toml").resolve()
    tokens = [secrets.token_hex(32) for _ in range(2)]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        token = root / "token"
        token.touch(mode=0o600)
        token.write_text(tokens[0] + "\n")
        env.update(MEGA2_PUSH_TOKEN_FILE=str(token), MEGA_SNOWFLAKE_DOMAIN=project, MEGA2_PRIVATE_REVISION="first")
        isolation = root / "isolation.yml"
        isolation.write_text("""services:
  postgres:
    ports: !reset []
  redis:
    ports: !reset []
  rustfs:
    ports: !reset []
  mega2:
    ports: !override ["127.0.0.1::8000"]
""")
        stack = ["compose", "--env-file", "/dev/null", "-p", project, "-f", base + ".yml"]
        if mode != "base":
            stack += ["-f", base + "." + mode + ".yml"]
        stack += ["-f", str(isolation), "--profile", "upgrade"]
        empty()
        try:
            exercise()
        finally:
            cleanup()
PY

