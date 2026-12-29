#!/usr/bin/env bash
# Run with the two verified KRD32 image pins. Uses only disposable projects.
set -euo pipefail
cd "$(dirname "$0")/.."
exec python3 -I -u - <<'PY'
from contextlib import contextmanager, ExitStack
from pathlib import Path
import hashlib
import json
import os
import re
import secrets
import signal
import socket
import subprocess as sp
import tempfile
import time

if not __debug__:
    raise RuntimeError("assertions required")

image = os.environ["KRD32_IMAGE_ID"]
tag = os.environ["KRD32_TAG"]
previous = "docker.io/genedna/mega2@sha256:a4fd7f812d1c6d388df7b82271ff4b0dad61814df24254beab24e6439b82525f"
source = Path("linux-storage-only-compose.yml").read_text()
template = re.compile(r"^name: mega2-linux$", re.M)
assert len(template.findall(source)) == 1
clean_env = {k: v for k, v in os.environ.items() if not k.startswith(("MEGA", "COMPOSE_"))}


def docker(*args):
    return sp.check_output(["docker", *args], env=clean_env, text=True, timeout=240).strip()


def inspect(kind, ref):
    obj, = json.loads(docker(kind, "inspect", ref))
    return obj


def pins():
    assert re.fullmatch("sha256:[a-f0-9]{64}", image)
    assert inspect("image", tag)["Id"] == inspect("image", image)["Id"] == image
    assert inspect("image", previous)["Id"] != image


def wait_for(check, count=60):
    for _ in range(count):
        if check():
            return
        time.sleep(1)
    raise AssertionError("Timed out waiting for test service")


def reserve():
    with ExitStack() as stack:
        ports = []
        for _ in range(6):
            sock = stack.enter_context(socket.socket())
            sock.bind(("127.0.0.1", 0))
            ports.append(str(sock.getsockname()[1]))
        return ports


def items(kind, label):
    flags = ["-a"] if kind == "container" else []
    if kind != "volume":
        flags.append("--no-trunc")
    return docker(kind, "ls", *flags, "-q", "--filter", "label=" + label).splitlines()


def empty():
    for kind in ("container", "volume", "network"):
        for key in ("com.docker.compose.project", "ai.gitmega.deploy-local.private", "krd53.owner"):
            assert not items(kind, key + "=" + project)
        options = ["-a"] if kind == "container" else []
        assert not docker(kind, "ls", *options, "-q", "--filter", "name=^/?" + project)


def cleanup():
    for kind in ("container", "network", "volume"):
        for key in ("com.docker.compose.project", "ai.gitmega.deploy-local.private", "krd53.owner"):
            for ref in items(kind, key + "=" + project):
                obj = inspect(kind, ref)
                assert obj["Name" if kind == "volume" else "Id"] == ref
                labels = obj["Config"]["Labels"] if kind == "container" else obj["Labels"]
                assert labels[key] == project
                if kind == "container":
                    docker("rm", "-fv", ref)
                else:
                    docker(kind, "rm", ref)
    empty()
    print("Cleanup verified")


def credentials():
    return root / "state" / "secrets" / project


def service(name):
    ids = docker("ps", "-aq", "--no-trunc", "--filter", "label=com.docker.compose.project=" + project,
                 "--filter", "label=com.docker.compose.service=" + name,
                 "--filter", "label=com.docker.compose.oneoff=False").splitlines()
    if ids:
        cid, = ids
        return inspect("container", cid)


def request(path):
    proc = sp.run(["curl", "--noproxy", "*", "--connect-timeout", "2", "--max-time", "5",
                   "-so", "/dev/null", "-w", "%{http_code}", "http://127.0.0.1:" + ports[0] + path],
                  text=True, capture_output=True)
    return proc.returncode == 0 and proc.stdout == "200"


def identity():
    redis = service("redis")
    cid = redis["Id"]
    info = docker("exec", cid, "redis-cli", "--raw", "INFO", "server")
    run = re.search(r"^run_id:([0-9a-f]{40})$", info, re.M)[1]
    mount, = (m for m in redis["Mounts"] if m["Destination"] == "/data")
    assert mount["Name"] == project + "_mega2-redis"
    return cid, run, mount["Name"]


def install(stage, error=None, **options):
    print("Running installer", stage)
    pins()
    result = sp.run(["bash", "-c", r"""
source ./deploy-local.sh
trap cleanup_tmp EXIT
exec 4>&2
tui_init
make_tmp
HOST_OS=linux
STATE_DIR=$1/state
export MEGA2_DEPLOY_DIR=$1/state
export MEGA2_DEPLOY_PULL_POLICY=never
DL_PROJECT=$2
DEPLOY_PULL_POLICY=never
prepare_deployment "$1/linux-storage-only-compose.yml"
test "$PROJECT" = "$2"
ACCESS=external
case "${BIND_SERVICE:-}" in
    rustfs) VOL_DIR_RUSTFS="$1/bind/rustfs" ;;
    mega2) VOL_DIR_MEGA2="$1/bind/mega2" ;;
esac
BIND_IP=$3 DOMAIN=workspace.mega2.internal GW_WEB=""
PORT_MEGA2=$4 PORT_POSTGRES=$5 PORT_REDIS=$6 PORT_RUSTFS=$7 GW_GIT=$8 GW_S3=$9
IMAGE_MEGA2=${10}
ARTIFACTS_ENABLED=true OCI_ENABLED=true
# The internal bridge gateway belongs to the Linux engine. Probe it there
# on Docker Desktop / OrbStack without publishing any test ingress on the LAN.
if [[ "$(uname -s)" == Darwin ]]; then
  curl() {
    if [[ "$*" == *"--cacert "* ]]; then
      local ca="$GATEWAY_DIR/ca/ca.crt"
      docker run --rm --pull never --network host --label "krd53.owner=$PROJECT" \
        --mount "type=bind,source=$ca,target=$ca,readonly" --entrypoint curl "$IMAGE_MEGA2" "$@"
    else
      command curl "$@"
    fi
  }
fi
dl_ensure_modules
ENGINE_SNAPSHOT=$(dl_engine_snapshot)
ENGINE_ENDPOINT=$(run_python_code 'import json, sys; print(json.loads(sys.argv[1])["endpoint"])' "$ENGINE_SNAPSHOT")
apply_stack
""", "_", str(root), project, address, *ports, image], env=dict(clean_env, MEGA2_DEPLOY_LANG="en", **options),
                    text=True, stdout=sp.PIPE, stderr=sp.STDOUT, timeout=600)
    logs = list((root / "state/logs").glob("*.log"))
    report = result.stdout + (max(logs, key=lambda x: x.stat().st_mtime_ns).read_text() if logs else "")
    for name in ("push-token", "rustfs-secret"):
        path = credentials() / name
        if path.exists():
            assert path.read_text().strip() not in report
            assert path.stat().st_mode & 0o777 == 0o600
    for env_name in ("rustfs.env", "mega2.env"):
        env_path = credentials() / env_name
        if env_path.exists():
            assert env_path.stat().st_mode & 0o777 == 0o600
            for raw_line in env_path.read_text().splitlines():
                if "=" in raw_line and "SECRET" in raw_line.split("=", 1)[0]:
                    secret_val = raw_line.split("=", 1)[1].strip()
                    if secret_val:
                        assert secret_val not in report
    if error:
        if result.returncode == 0 or error not in report:
            raise AssertionError(
                "Expected error " + repr(error) + " during " + stage
                + " (rc=" + str(result.returncode) + "):\n" + report[-4000:]
            )
        if stage not in ("wrong owner", "tampered token"):
            assert not service("mega2") or not service("mega2")["State"]["Running"]
        return
    if result.returncode:
        raise AssertionError("Installer failed during " + stage + " (rc=" + str(result.returncode) + "):\n" + report[-4000:])
    assert "mega2 image " + image in report
    assert ("mega2-data-migrate image " + image in report) == (options.get("BIND_SERVICE") != "mega2")
    if stage in ("fresh", "recovery"):
        assert "mega2-snowflake-cutover image " + image in report
    app = service("mega2")
    assert app["Image"] == image and app["Config"]["User"] == "10001:10001"
    assert (credentials() / "push-token").read_text().strip() not in str(app["Config"]["Env"])
    if (credentials() / "rustfs.env").is_file():
        assert (credentials() / "rustfs.env").stat().st_mode & 0o777 == 0o600
    else:
        assert (credentials() / "rustfs-secret").read_text().strip() not in str(app["Config"]["Env"])
    assert docker("exec", app["Id"], "id", "-u") == "10001"
    mounts = {v["Destination"]: v for v in app["Mounts"]}
    for target in ("/etc/mega2", "/run/secrets"):
        vol = mounts[target]
        assert vol["Type"] == "volume" and not vol["RW"]
        assert inspect("volume", vol["Name"])["Labels"]["ai.gitmega.deploy-local.private"] == project
    docker("exec", app["Id"], "/bin/sh", "-ec", """
        for file in /etc/mega2/config.toml /etc/mega2/config.gateway.toml /run/secrets/mega2-push-token; do
            test -r "$file"
            test "$(stat -c %u:%g:%a "$file")" = 10001:10001:400
        done
    """)
    wait_for(lambda: request("/readyz"))
    print(stage, "verified")
    checksum = docker("exec", app["Id"], "sha256sum", "/run/secrets/mega2-push-token").split()[0]
    assert checksum == hashlib.sha256((credentials() / "push-token").read_bytes()).hexdigest()
    assert len(items("volume", "ai.gitmega.deploy-local.private=" + project)) == 2
    return mounts["/run/secrets"]["Name"]


def data_checks():
    # Exercise the same directory preparation used by the Linux installer.
    assert os.geteuid() != 0, "run the installer test as an ordinary Docker user"
    import importlib, sys
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as py_unpack:
        sp.check_call([
            "bash", "-c",
            'source ./deploy-local.sh; dl_write_payload "$1"', "_", py_unpack
        ], stdout=sp.DEVNULL)
        sys.path.insert(0, py_unpack)
        try:
            mod = importlib.import_module("deploy_local.py.app")
        finally:
            sys.path.remove(py_unpack)
        ns = vars(mod)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp).resolve() / "new"
        try:
            ns["prepare_data"](path, image)
            if os.uname().sysname == "Linux":
                assert (path.stat().st_uid, path.stat().st_gid, path.stat().st_mode & 0o777) == (10001, 10001, 0o700)
        finally:
            # The parent is ours. A recursive cleanup cannot open the UID 10001 directory.
            if path.exists():
                path.rmdir()
        token = path.parent / "token"
        token.write_text(secrets.token_hex(32))
        token.chmod(0o640)
        try:
            ns["private_source"](token)
        except ValueError as error:
            assert "0400 or 0600" in str(error)
        else:
            raise AssertionError("accepted a group-readable source")
        token.chmod(0o600)
        ns["private_source"](token)
        existing = path.parent / "existing"
        existing.mkdir()
        if os.uname().sysname == "Linux" and os.geteuid() != 10001:
            existing.chmod(0o700)
            try:
                ns["prepare_data"](existing, image)
            except sp.CalledProcessError as error:
                assert error.returncode == 1 and "10001:10001" in error.cmd
            else:
                raise AssertionError("accepted an unwritable directory")
            assert existing.stat().st_uid == os.geteuid()
        existing.chmod(0o777)
        old = existing.stat()
        ns["prepare_data"](existing, image)
        assert old.st_uid != 0 and (old.st_uid, old.st_gid, old.st_mode) == (
            existing.stat().st_uid, existing.stat().st_gid, existing.stat().st_mode)
        link = path.parent / "link"
        link.symlink_to(existing)
        try:
            ns["prepare_data"](link, image)
        except ValueError as error:
            assert "symlink" in str(error)
        else:
            raise AssertionError("accepted a symlink")
        assert link.is_symlink() and not list(existing.iterdir())
    print("Directory checks verified")


def wrong_owner():
    # Change only our newly stamped token volume immediately before the
    # non-root read check. All other Docker calls go to the real daemon.
    import shutil
    helper = root / "docker"
    helper.write_text(r"""#!/usr/bin/env bash
set -euo pipefail
if [[ "$1" == run && "$*" == *"10001:10001"*"target=/secrets,volume-nocopy,readonly"* ]]; then
  for arg in "$@"; do
    case "$arg" in
      type=volume,source=mega2-secrets-*,target=/secrets,volume-nocopy,readonly)
        vol=${arg#*source=}
        vol=${vol%%,*}
        owner=$("$ENGINE" volume inspect -f '{{index .Labels "ai.gitmega.deploy-local.private"}}' "$vol")
        test "$owner" = "$EXPECTED_PROJECT"
        "$ENGINE" run --rm --network none --label "krd53.owner=$owner" --user 0:0 --pull never \
          -v "$vol:/check" --entrypoint chown "$EXPECTED_IMAGE" 0:0 /check/mega2-push-token
        touch "$FAULT"
        ;;
    esac
  done
fi
exec "$ENGINE" "$@"
""")
    helper.chmod(0o700)
    previous_id = service("mega2")["Id"]
    fault = root / "injected"
    install("wrong owner", "Installation stopped", ENGINE=shutil.which("docker"),
            EXPECTED_IMAGE=image, EXPECTED_PROJECT=project, FAULT=str(fault),
            PATH=str(root) + os.pathsep + os.environ["PATH"])
    assert fault.exists()
    assert service("mega2")["Id"] == previous_id and request("/readyz")
    assert len(items("volume", "ai.gitmega.deploy-local.private=" + project)) == 2



def legacy_upgrade():
    # Run the historical image as root with RDB-only Redis, keeping the exact
    # host ports, logical endpoints and named volumes across the cutover.
    old = template.sub("name: " + project, source)
    legacy_s3_secret = secrets.token_hex(32)
    old = old.replace("rustfs_secret", legacy_s3_secret)
    for default, port in zip(("9000", "15433", "16380", "29000"), ports):
        if default == "9000":
            old = old.replace('"-p", "9000"', '"-p", "' + port + '"')
            old = old.replace("9000/api/openapi.json", port + "/api/openapi.json")
        else:
            old = old.replace("127.0.0.1:" + default, "127.0.0.1:" + port)
    base = root / "legacy.yml"
    base.write_text(old)
    override = root / "rdb.json"
    override.write_text(json.dumps({"services": {
        "postgres": {"healthcheck": {"start_period": "120s"}},
        "redis": {"command": ["redis-server", "--appendonly", "no"]},
        "mega2": {"image": previous, "user": "0:0"},
    }}))
    stack = ["compose", "-p", project, "-f", str(base)]
    legacy = stack + ["-f", str(override)]
    docker(*legacy, "up", "-d", "--pull", "never", "--wait", "postgres", "redis", "rustfs-init")
    docker(*legacy, "up", "-d", "--no-deps", "--pull", "never", "--wait", "mega2")
    app = service("mega2")
    assert app["Image"] == inspect("image", previous)["Id"]
    assert docker("exec", app["Id"], "id", "-u") == "0"
    api = "http://127.0.0.1:" + ports[0] + "/api/v1/"
    curl = ["curl", "--noproxy", "*", "--connect-timeout", "2", "--max-time", "8", "-fsS"]
    payload = {"path": "/project", "name": "retained.txt", "content": "legacy data",
               "is_directory": False, "skip_build": True}
    body = sp.check_output([*curl, "-H", "Content-Type: application/json", "--data-binary",
                            json.dumps(payload), api + "create-entry"])
    assert json.loads(body)["req_result"] is True
    volume = project + "_mega2-data"
    assert inspect("volume", volume)["Labels"]["com.docker.compose.project"] == project
    docker(*legacy, "stop", "mega2")
    helper = ["run", "--rm", "--pull", "never", "--label", "krd53.owner=" + project,
              "--user", "0:0", "--network", "none", "--entrypoint", "sh", "-v", volume + ":/old", image, "-ec"]
    docker(*helper, "cd /old; test -s vault/core_key.json; touch keep; chown 21001:21002 keep")
    rd = identity()
    cid = rd[0]

    def redis(*args):
        return docker("exec", cid, "redis-cli", "--raw", *args)

    def backup(path):
        checksum = docker("exec", cid, "sha256sum", path).split()[0]
        target = root / Path(path).name
        docker("cp", cid + ":/data/" + path, str(target))
        assert hashlib.sha256(target.read_bytes()).hexdigest() == checksum
        return target

    assert redis("SET", "installer:sentinel", "kept") == "OK"
    install("unmanaged legacy", "UNMANAGED_VOLUME")
    assert identity() == rd
    cred_dir = credentials()
    cred_dir.mkdir(parents=True, exist_ok=True)
    cred_dir.chmod(0o700)
    for fname, val in (
        ("postgres-password", "mega2_local_password\n"),
        ("rustfs-access", "rustfs\n"),
        ("rustfs-secret", legacy_s3_secret + "\n"),
    ):
        fpath = cred_dir / fname
        fpath.write_text(val, encoding="utf-8")
        fpath.chmod(0o600)
    (root / "linux-storage-only-compose.yml").write_text(old, encoding="utf-8")
    install("reject RDB", "Redis must use AOF")
    assert identity() == rd
    wait_for(lambda: not redis("--scan", "--pattern", "mega2:snowflake:worker:*"))
    assert redis("SAVE") == "OK"
    docker("exec", cid, "redis-check-rdb", "dump.rdb")
    backup("dump.rdb")
    for key, value in (("maxmemory-policy", "noeviction"), ("appendfsync", "always"), ("appendonly", "yes")):
        assert redis("CONFIG", "SET", key, value) == "OK"

    def rewritten():
        status = dict(line.split(":", 1) for line in redis("INFO", "persistence").splitlines() if ":" in line)
        return (status["aof_enabled"] == "1" and int(status["aof_rewrites"]) > 0
                and status["aof_rewrite_in_progress"] == status["aof_rewrite_scheduled"] == "0"
                and status["aof_last_bgrewrite_status"] == status["aof_last_write_status"] == "ok")

    wait_for(rewritten)
    manifest = "appendonlydir/appendonly.aof.manifest"
    docker("exec", cid, "redis-check-aof", manifest)
    for record in backup(manifest).read_text().splitlines():
        name = record.split()[1]
        assert re.fullmatch(r"appendonly\.aof\.\d+\.(base\.rdb|incr\.aof)", name)
        backup("appendonlydir/" + name)
    docker(*stack, "up", "-d", "--no-deps", "--wait", "--pull", "never", "redis")
    after = identity()
    assert rd[0] != after[0] and rd[1] != after[1] and rd[2] == after[2]
    cid = after[0]
    assert redis("GET", "installer:sentinel") == "kept"
    install("reject unconfirmed history", "Recovery receipt missing")
    pg = service("postgres")["Id"]

    def query(sql):
        return int(docker("exec", pg, "psql", "-XAt", "-v", "ON_ERROR_STOP=1", "-U", "mega2",
                          "-d", "mega2", "-c", sql))

    def clocks():
        return (time.time_ns() // 1_000_000, int(redis("TIME").splitlines()[0]) * 1000,
                query("SELECT floor(extract(epoch FROM clock_timestamp())*1000)::bigint"),
                int(docker(*helper, "date +%s")) * 1000)

    # Only this isolated domain issued IDs. Both producers have been fenced.
    latest = (query("SELECT max(id) FROM mega_commit") >> 14) + 1582136402000
    through = max(latest, *clocks()) + 3000
    wait_for(lambda: min(clocks()) > through, 30)
    install("recovery", MEGA2_DEPLOY_RECOVER_THROUGH_MS=str(through))
    assert identity() == after
    assert docker(*helper, "stat -c %u:%g /old/keep /old/vault/core_key.json").splitlines() == [
        "21001:21002", "10001:10001"]
    install("reentry")
    assert identity() == after
    response = json.loads(sp.check_output([*curl, api + "blob?path=/project/retained.txt"]))
    assert response["req_result"] is True and response["data"] == "legacy data"
    print("v0.45.12 upgrade and readback verified")



def interrupted(signum, _):
    raise SystemExit(128 + signum)


@contextmanager
def fixture():
    global root, address, project, ports
    pins()
    project = "krd53-" + secrets.token_hex(16)
    empty()
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        (root / "linux-storage-only-compose.yml").write_text(template.sub("name: " + project, source))
        ports = reserve()
        try:
            net = docker("network", "create", "--internal", "--label", "krd53.owner=" + project, project + "-tls")
            address = inspect("network", net)["IPAM"]["Config"][0]["Gateway"]
            yield
        finally:
            cleanup()


for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
    signal.signal(sig, interrupted)

pins()
data_checks()
for service_name in ("rustfs", "mega2"):
    with fixture():
        # Only this fixture owns this newly created bind parent. Reclaim it
        # through the parent even when UID 10001 owns the child.
        parent = root / "bind"
        parent.mkdir(mode=0o700)
        marker = parent / project
        marker.touch()
        try:
            install("fresh", BIND_SERVICE=service_name)
            target = "/data" if service_name == "rustfs" else "/var/lib/mega2"
            mount, = (m for m in service(service_name)["Mounts"] if m["Destination"] == target)
            assert mount["Type"] == "bind" and mount["Source"] == str(parent / service_name)
            assert identity()[2] == project + "_mega2-redis"
            print(service_name, "bind verified")
        finally:
            cleanup()
            assert parent.resolve() == parent and marker.is_file()
            docker("run", "--rm", "--pull", "never", "--network", "none", "--user", "0:0",
                   "--label", "krd53.owner=" + project, "--entrypoint", "sh", "--mount",
                   "type=bind,source=" + str(parent) + ",target=/fixture", image, "-ec",
                   'test -f "/fixture/$1"; find /fixture -xdev -mindepth 1 -delete', "cleanup", project)
            assert not list(parent.iterdir())

with fixture():
    first = install("fresh")
    original = identity()
    assert service("postgres")["Config"]["Healthcheck"]["StartPeriod"] == 120_000_000_000
    saved_compose_text = (credentials() / "deploy-local.compose.yml").read_text()
    if saved_compose_text.lstrip().startswith("{"):
        assert json.loads(saved_compose_text)["services"]["postgres"]["healthcheck"]["start_period"] in ("120s", "2m0s")
    else:
        assert "start_period: 120s" in saved_compose_text
    second = install("rerun")
    assert first != second and identity() == original
    docker("rm", "-fv", service("mega2")["Id"])
    third = install("rebuild")
    assert third != second and identity() == original
    def sync_push_token(raw_bytes):
        token.write_bytes(raw_bytes)
        token.chmod(0o600)
        gen = credentials() / ".generation.json"
        if gen.is_file():
            doc = json.loads(gen.read_text(encoding="utf-8"))
            if "persistent_push_token_sha256" in doc:
                doc["persistent_push_token_sha256"] = hashlib.sha256(raw_bytes).hexdigest()
                gen.write_text(json.dumps(doc) + "\n", encoding="utf-8")
                gen.chmod(0o600)

    token = credentials() / "push-token"
    old = token.read_bytes()
    new_token = (secrets.token_hex(32) + "\n").encode("utf-8")
    token.write_bytes(new_token)
    install("tampered token", "CREDENTIAL_CONFLICT")
    assert service("mega2")["State"]["Running"] and identity() == original
    sync_push_token(new_token)
    rotated = install("rotation")
    assert third != rotated and identity() == original
    wrong_owner()
    assert identity() == original
    sync_push_token(old)
    assert rotated != install("rollback") and identity() == original

with fixture():
    legacy_upgrade()
PY
