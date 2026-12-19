#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

exec python3 - <<'PY'
import hashlib
import json
import os
import re
import secrets
import signal
import subprocess
from contextlib import ExitStack

if not __debug__:
    raise RuntimeError("assertions required")

project = "krd43-" + secrets.token_hex(16)
key = "mega2.test.volume"
label = key + "=" + project
network = project + "-net"
service = "mega2-data-migrate"
os.environ.update(MEGA2_IT_NETWORK=network, COMPOSE_PROFILES="")
compose = ["compose", "--env-file", os.devnull, "-p", project,
           "-f", "docker/docker-compose.test.yml", "-f", "-", "--profile", "app"]


def docker(*args, **kw):
    result = subprocess.check_output(["docker", *args], text=True, timeout=120, **kw)
    if interrupted_by:
        raise SystemExit(128 + interrupted_by)
    return result.strip()


def resources(kind, match):
    flags = ["-a"] if kind == "container" else []
    if kind != "volume":
        flags.append("--no-trunc")
    return docker(kind, "ls", *flags, "-q", "--filter", match).splitlines()


def check_empty():
    for kind in ("container", "network", "volume"):
        assert not resources(kind, "label=" + label)
        assert not resources(kind, "label=com.docker.compose.project=" + project)
        assert not resources(kind, "name=^" + project + "[-_]")


def owned(kind, ref):
    assert re.fullmatch("[0-9a-f]{64}", ref)
    obj, = json.loads(docker(kind, "inspect", ref))
    assert obj["Name" if kind == "volume" else "Id"] == ref
    labels = obj["Config"]["Labels"] if kind == "container" else obj["Labels"]
    assert labels[key] == project
    if kind != "volume":
        assert labels["com.docker.compose.project"] == project
    return obj


def remove(kind):
    # Rescan by the preclaimed label even if Docker lost a create response.
    for ref in resources(kind, "label=" + label):
        owned(kind, ref)
        if kind == "container":
            docker("rm", "-fv", ref)
        else:
            docker(kind, "rm", ref)
    assert not resources(kind, "label=" + label)


def volume():
    ref = docker("volume", "create", "--label", label)
    owned("volume", ref)
    return {"name": ref, "external": True}


def run(*args):
    ref = docker(*compose, "run", "-d", "--no-deps", "--label", label,
                 service, *args, input=override)
    obj = owned("container", ref)
    assert obj["Config"]["Labels"]["com.docker.compose.service"] == service
    mounts = {m["Destination"]: m["Name"] for m in obj["Mounts"] if m["Type"] == "volume"}
    assert mounts == {"/var/lib/mega2": data["name"], "/data": outside["name"]}
    status = docker("wait", ref)
    output = docker("logs", ref)
    assert status == "0", (status, output)
    owned("container", ref)
    docker("rm", "-v", ref)
    return output


seed = """
cd /var/lib/mega2
chmod 0750 .
mkdir -m 0700 vault
printf 'old bytes' > vault/core_key.json
chmod 0600 vault/core_key.json
printf keep > other
chmod 0640 other
chown 21001:21002 other
printf external > /data/target
chmod 0600 /data/target
ln -s /data/target link
ln -s missing broken
"""
snapshot = """
cd /var/lib/mega2
find . -exec stat -c '%n %u:%g %a' {} +
stat -c '%n %u:%g %a' /data/target
readlink link
readlink broken
sha256sum vault/core_key.json other /data/target
"""
expected = [
    ". 10001:10001 750", "./vault 10001:10001 700",
    "./vault/core_key.json 10001:10001 600", "./other 21001:21002 640",
    "./link 10001:10001 777", "./broken 10001:10001 777",
    "/data/target 0:0 600", "/data/target", "missing",
]
for path, content in (("vault/core_key.json", b"old bytes"), ("other", b"keep"),
                      ("/data/target", b"external")):
    expected.append(hashlib.sha256(content).hexdigest() + "  " + path)


interrupted_by = None


def interrupted(signum, _):
    # Let an in-flight create finish before enumerating owned resources.
    global interrupted_by
    interrupted_by = signum


def begin_cleanup():
    global interrupted_by
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, signal.SIG_IGN)
    interrupted_by = None


check_empty()
with ExitStack() as cleanup:
    cleanup.callback(check_empty)
    for kind in ("volume", "network", "container"):
        cleanup.callback(remove, kind)
    cleanup.callback(begin_cleanup)
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, interrupted)

    data, outside = volume(), volume()
    assert data != outside
    override = json.dumps({
        "volumes": {"mega2-data": data, "sentinel": outside},
        "networks": {"default": {"internal": True, "labels": [label]}},
        "services": {service: {"volumes": ["sentinel:/data"]}},
    })
    run("-ec", seed)
    reference = sorted(expected)
    assert sorted(run("-ec", snapshot).splitlines()) == sorted(
        row.replace("10001:10001", "0:0") for row in reference
    )
    for attempt in (1, 2):
        run()
        assert sorted(run("-ec", snapshot).splitlines()) == reference
        print("Migration verified", attempt)
    changed = run("-ec", "printf changed > /var/lib/mega2/vault/core_key.json\n" + snapshot)
    assert sorted(changed.splitlines()) != reference
print("Content negative control and cleanup verified")
PY
