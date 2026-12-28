#!/usr/bin/env python3
"""Prepare private credentials and run the opt-in local MegaUI build stack."""
import argparse
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import uuid

ROOT = Path(__file__).resolve().parents[1]
BASE_COMPOSE = "linux-megaui-compose.yml"
FILES = ("mst2_token", "orion_signing", "orion_password", "orion_admin_secret",
         "orion_secret", "ci_callback")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def private_directory(path):
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
            and info.st_mode & 0o077 == 0, f"Expected a private, owned directory at {path}")


def validate_path(path):
    # The mount path must be unambiguous to both Compose and the Docker daemon.
    require(path.is_absolute() and path.resolve() == path and not set(str(path)) & set("\n\r:$"),
            f"Expected a canonical absolute path at {path}")
    siblings = (ROOT.parent / name for name in ("megaui", "orion2", "scorpiofs"))
    for checkout in (ROOT, *siblings):
        require(not path.is_relative_to(checkout.resolve()),
                "Place state and workspaces outside all build contexts")


def prepare(state, runtime):
    validate_path(state)
    validate_path(runtime)
    require(not state.is_relative_to(runtime) and not runtime.is_relative_to(state),
            "Credential state and workspace runtime must be separate")
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    private_directory(state)
    bundle = state / "private"
    # Publish the entire identity once. Never repair a partial set by silently
    # rotating a key while PostgreSQL, RustFS or a cache still uses the old one.
    if not os.path.lexists(bundle):
        require(not any(state.iterdir()), "Refusing to initialize nonempty state")
        with tempfile.TemporaryDirectory(dir=state) as scratch:
            stage = Path(scratch) / "private"
            stage.mkdir(mode=0o700)
            values = {name: secrets.token_hex(32) for name in FILES}
            values["orion_admin_key"] = "admin" + secrets.token_hex(10)
            values["orion_key"] = "build" + secrets.token_hex(10)
            values["orion_database"] = (
                f"postgres://orion:{values['orion_password']}@127.0.0.1:15434/orion"
            )
            values["instance"] = str(uuid.uuid4())
            for key, value in values.items():
                file = stage / key
                file.write_text(value, encoding="ascii")
                # Compose bind-mounts each individual file for different UIDs.
                # Both host parents are 0700. No service sees the entire bundle.
                file.chmod(0o444)
            stage.rename(bundle)
    private_directory(bundle)
    keys = (*FILES, "orion_admin_key", "orion_key", "orion_database", "instance")
    for name in keys:
        path = bundle / name
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                and info.st_nlink == 1 and stat.S_IMODE(info.st_mode) == 0o444
                and 0 < info.st_size <= 256, f"Unsafe or incomplete identity file {name}")
    values = {key: (bundle / key).read_text(encoding="ascii") for key in keys}
    require(all(re.fullmatch("[0-9a-f]{64}", values[key]) for key in FILES)
            and len({values[key] for key in FILES}) == len(FILES),
            "Invalid or overlapping credentials")
    require(re.fullmatch("admin[0-9a-f]{20}", values["orion_admin_key"])
            and re.fullmatch("build[0-9a-f]{20}", values["orion_key"]),
            "Invalid storage identity")
    require(values["orion_database"] ==
            f"postgres://orion:{values['orion_password']}@127.0.0.1:15434/orion",
            "Unexpected Orion database or password")
    identity = str(uuid.UUID(values["instance"]))
    require(identity == values["instance"] and uuid.UUID(identity).version == 4,
            "Invalid MST/2 instance")
    runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
    private_directory(runtime)
    workspaces = runtime / identity
    workspaces.mkdir(mode=0o755, exist_ok=True)
    info = workspaces.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
            and not info.st_mode & 0o022, "Unsafe workspace directory")
    return {
        "ORION_SECRET_DIR": str(bundle),
        "MEGA2_MST2_INSTANCE_UUID": identity,
        "SCORPIO_WORKSPACE_DIR": str(workspaces),
    }


def local_engine():
    context = subprocess.check_output(
        ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
        text=True,
    ).strip()
    # A selected DOCKER_CONTEXT overrides DOCKER_HOST. Never let a local
    # socket in the environment mask a remote active context.
    endpoint = context if os.getenv("DOCKER_CONTEXT") else (os.getenv("DOCKER_HOST") or context)
    require(endpoint.startswith("unix:///"), "Use a local Linux Docker Engine")


def existing_postgres(project):
    """Read the registered address before replacing a dynamic bridge."""
    local_engine()
    base = ["docker", "compose", "-p", project, "-f", str(ROOT / BASE_COMPOSE)]
    container = subprocess.check_output([*base, "ps", "-q", "postgres"], text=True).strip()
    if not container:
        volumes = subprocess.check_output([
            "docker", "volume", "ls", "-q", "--filter", f"label=com.docker.compose.project={project}",
            "--filter", "label=com.docker.compose.volume=mega2-postgres",
        ], text=True)
        require(not volumes.strip(), "Existing PostgreSQL volume. Start its original postgres "
                "service before init or pass --postgres-ipv4 with the registered IP/prefix.")
        return None
    networks = json.loads(subprocess.check_output([
        "docker", "inspect", "-f", "{{json .NetworkSettings.Networks}}", container,
    ]))
    bridge = networks.get(project + "_default")
    require(bridge and bridge.get("IPAddress"), "Expected the Linux review stack's default network")
    current = ipaddress.IPv4Interface(f"{bridge['IPAddress']}/{bridge['IPPrefixLen']}")
    # Read the catalog over the container's local socket. Never rewrite or
    # rebind a database identity, even if Docker has already changed its IP.
    sql = ["docker", "exec", container, "psql", "-XqAt", "-v", "ON_ERROR_STOP=1",
           "-U", "mega2", "-d", "mega2", "-c"]
    exists = subprocess.check_output(
        [*sql, "SELECT to_regclass('public.mst2_metadata_namespace') IS NOT NULL"], text=True,
    ).strip()
    if exists == "f":
        return str(current)
    registered = subprocess.check_output([
        *sql, "SELECT host(server_address::inet) FROM public.mst2_metadata_namespace "
              "WHERE singleton=1 AND graph_domain='generic-v1'",
    ], text=True).strip()
    require(registered and ipaddress.IPv4Address(registered) in current.network,
            "Registered primary is outside the current network. Pass the original IP/prefix explicitly.")
    return f"{registered}/{current.network.prefixlen}"


def postgres_network(state, project, identity, requested, init):
    path = state / "postgres-ipv4"
    saved = os.path.lexists(path)
    if saved:
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                and info.st_nlink == 1 and info.st_size < 64, "Invalid saved PostgreSQL address")
        spec = path.read_text(encoding="ascii").strip()
        require(not requested or requested == spec, "Refusing to change the saved database address")
    else:
        require(init, "Run init to capture the PostgreSQL address first")
        # Give a new project a small, stable private bridge. An existing
        # installation always keeps the address it originally registered.
        spec = (requested or existing_postgres(project)
                or f"10.231.{uuid.UUID(identity).int % 256}.2/28")
    ip = ipaddress.IPv4Interface(spec)
    net = ip.network
    private = [ipaddress.IPv4Network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]
    require(any(net.subnet_of(block) for block in private)
            and 8 <= net.prefixlen <= 28 and net[1] < ip.ip < net.broadcast_address,
            "Expected a private PostgreSQL IPv4 address/prefix, e.g. 172.20.0.3/16")
    dynamic = next(subnet for subnet in net.subnets() if ip.ip not in subnet)
    if not saved:
        with path.open("x", encoding="ascii") as stream:
            stream.write(str(ip) + "\n")
    # Compose creates bridges concurrently. Auto-allocation of either new
    # network can steal the original bridge's subnet during "down" + "up".
    # Use a separate private block, with overridable subnets for site routing.
    pool = "172.30" if net.overlaps(ipaddress.IPv4Network("10.232.0.0/16")) else "10.232"
    prefix = f"{pool}.{uuid.UUID(identity).int % 256}"
    return {"MEGA2_PG_ADDRESS": str(ip.ip), "MEGA2_PG_SUBNET": str(net),
            "MEGA2_PG_DYNAMIC": str(dynamic),
            "ORION_STORAGE_SUBNET": os.getenv("ORION_STORAGE_SUBNET", f"{prefix}.0/28"),
            "ORION_EXEC_SUBNET": os.getenv("ORION_EXEC_SUBNET", f"{prefix}.16/28")}


def reuse_live_bridge(project, expected, arguments):
    """Avoid replacing an original, healthy Linux stack's dynamic network.

    Changing that network would also restart Redis and invalidate active
    Snowflake bindings. A cold start uses the persisted, static address.
    """
    base = ["docker", "compose", "-p", project, "-f", str(ROOT / BASE_COMPOSE)]
    containers = subprocess.check_output(
        [*base, "ps", "-q", "--status", "running", "postgres", "redis", "rustfs"], text=True,
    ).split()
    if not containers:
        return False
    bridge = project + "_default"
    blocks = json.loads(subprocess.check_output(
        ["docker", "network", "inspect", "--format", "{{json .IPAM.Config}}", bridge],
    ))
    if any(item.get("IPRange") == expected["MEGA2_PG_DYNAMIC"] for item in blocks):
        return False
    require(len(containers) == 3, "Start the original postgres, redis and rustfs services before adoption")
    require(not any(arg in ("--force-recreate", "--always-recreate-deps", "--pull=always")
                    or (arg == "--pull" and arguments[i+1:i+2] == ["always"])
                    for i, arg in enumerate(arguments)),
            "Do not replace running storage during adoption")
    # Check labels, image IDs and the actual address before trusting a live
    # stack. Each inspect is formatted to exclude the services' environment.
    hashes = dict(row.split() for row in subprocess.check_output(
        [*base, "config", "--hash=postgres,redis,rustfs"], text=True,
    ).splitlines())
    fmt = ('{{index .Config.Labels "com.docker.compose.service"}} '
           '{{index .Config.Labels "com.docker.compose.config-hash"}} '
           '{{.Config.Image}} {{.Image}} {{.State.Health.Status}} '
           '{{(index .NetworkSettings.Networks "' + bridge + '").IPAddress}}')
    rows = subprocess.check_output(["docker", "inspect", "-f", fmt, *containers], text=True)
    for row in rows.splitlines():
        name, checksum, image, current, health, address = row.split()
        local = subprocess.check_output(
            ["docker", "image", "inspect", "-f", "{{.Id}}", image], text=True,
        ).strip()
        require(health == "healthy" and hashes.pop(name, None) == checksum and local == current,
                f"Original {name} is unhealthy or has changed. Complete its normal upgrade first.")
        if name == "postgres":
            require(address == expected["MEGA2_PG_ADDRESS"],
                    "Current PostgreSQL address differs from its registered identity. "
                    "Follow the offline recovery procedure.")
    require(not hashes, "Could not verify all three storage services")
    return True


def preflight(workspaces):
    require(sys.platform == "linux" and Path("/dev/fuse").is_char_device(),
            "The build stack needs Linux and /dev/fuse")
    local_engine()
    propagation = subprocess.check_output(
        ["findmnt", "-n", "-o", "PROPAGATION", "-T", workspaces], text=True
    ).strip()
    require("shared" in propagation.split(","),
            "Choose --runtime-dir on a shared Linux mount (findmnt -T PATH -o PROPAGATION). "
            "Mount propagation on the host has not been changed.")


def compose_files(base_only, require_checks, live, compile_cache=False):
    require(not (base_only and compile_cache), "Compile caching requires the Orion stack")
    paths = [BASE_COMPOSE]
    if not live:
        paths.append("docker/compose.postgres-address.yml")
    if not base_only:
        paths.append("docker/compose.orion.yml")
    if require_checks:
        paths.append("docker/compose.orion-checks.yml")
    if compile_cache:
        paths.append("docker/compose.orion-compile.yml")
    return paths


def main():
    home = Path.home()
    state = Path(os.environ.get("XDG_STATE_HOME", home / ".local/state"))
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--state-dir", type=Path, help="private persistent directory for this project")
    p.add_argument("--runtime-dir", type=Path, default=runtime / "mega2-orion")
    p.add_argument("-p", "--project-name")
    p.add_argument("--postgres-ipv4", help="original IP/prefix or a free private subnet for a new stack")
    p.add_argument("--trusted-full-test", action="store_true",
                   help="mount the one-shot gate bridge on a dedicated trusted stack only")
    p.add_argument("--compile-cache", action="store_true",
                   help="persist CL-private Cargo state for trusted local reviews")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--base-only", action="store_true", help="use the Linux stack with just the stable database address")
    mode.add_argument("--require-checks", action="store_true",
                   help="enable signed callbacks and require passing CI to merge")
    p.add_argument("command", choices=("init", "config", "build", "up", "ps", "logs", "stop", "down", "exec", "run"))
    p.add_argument("args", nargs=argparse.REMAINDER)
    options = p.parse_args()
    project = options.project_name or os.getenv("COMPOSE_PROJECT_NAME") or "mega2-megaui-linux"
    require(re.fullmatch("[a-z0-9][a-z0-9_-]*", project), "Invalid Compose project name")
    # Tie the persistent identity to the same project as Docker's data volumes.
    # Explicit paths support existing deployments and state restored from backup.
    state = (options.state_dir or state / "mega2-orion" / project).absolute()
    if options.command != "init":
        require((state / "private").is_dir(), "Run init first with the same --state-dir")
    env = prepare(state, options.runtime_dir.absolute())
    env.update(postgres_network(state, project, env["MEGA2_MST2_INSTANCE_UUID"],
                                options.postgres_ipv4, options.command == "init"))
    if options.command == "init":
        print(f"Orion state ready at {state}. Keep this directory private and backed up.")
        return
    if options.command in ("up", "run") and not options.base_only:
        preflight(env["SCORPIO_WORKSPACE_DIR"])
    elif options.command != "config":
        local_engine()
    args = ["docker", "compose", "-p", project]
    os.chdir(ROOT)
    live = options.command in ("up", "run") and reuse_live_bridge(project, env, options.args)
    if live:
        print("Preserving the live Linux storage bridge and Redis process.", file=sys.stderr)
    for path in compose_files(options.base_only, options.require_checks, live, options.compile_cache):
        args.extend(["-f", path])
    if options.trusted_full_test:
        require(not options.base_only, "The gate needs Orion")
        bridge = Path(os.environ.get("MEGA2_TRUSTED_BRIDGE", ""))
        validate_path(bridge)
        private_directory(bridge)
        args.extend(["-f", "docker/compose.orion-trusted-full-test.yml"])
    args.extend([options.command, *options.args])
    os.execvpe("docker", args, dict(os.environ, **env))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        sys.exit(f"Orion Compose preparation failed: {exc}")
