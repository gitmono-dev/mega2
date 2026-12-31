"""One-shot data migration and Snowflake cutover under the installer's image hold."""

import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
import urllib.parse

from deploy_local.py.app import UPGRADE_SERVICES, die, env_of

_DOCKER = ("docker",)


# The gateway never mounts a host credential or the installer's state directory
# in the application. Each deployment gets a new pair of read-only volumes.
PRIVATE_LABEL = "ai.gitmega.deploy-local.private"
CONFIG_DIR = "/etc/mega2"
SECRET_DIR = "/run/secrets"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def private_source(path):
    import stat
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
            and stat.S_IMODE(info.st_mode) in (0o400, 0o600) and info.st_size > 0,
            "Expected a nonempty private file owned by the installer user (0400 or 0600)")


def engine(*args):
    return subprocess.check_output([*_DOCKER, *args], text=True, timeout=180).strip()


def inspect_resource(kind, ref):
    item, = json.loads(engine(kind, "inspect", ref))
    return item


def private_volumes(overlay):
    return {v["name"] for k, v in overlay.get("volumes", {}).items()
            if k in ("mega2-config", "mega2-secrets") and v.get("external")}


def retire_private(project, manifest):
    # Never enumerate or remove unrelated project volumes. A live reference
    # (including a stopped container) prevents deletion.
    path = Path(manifest)
    active = private_volumes(json.loads(path.read_text())) if path.is_file() else set()
    owned = engine("volume", "ls", "-q", "--filter", "label=" + PRIVATE_LABEL + "=" + project)
    for name in set(owned.splitlines()) - active:
        require(re.fullmatch(r"mega2-(config|secrets)-[a-f0-9]{32}", name), "Unexpected private volume name")
        labels = inspect_resource("volume", name).get("Labels") or {}
        require(labels.get(PRIVATE_LABEL) == project and labels.get(PRIVATE_LABEL + ".name") == name,
                "Unrecognized private volume")
        if not engine("ps", "-aq", "--filter", "volume=" + name):
            engine("volume", "rm", name)


def bind_arg(path, target):
    require("," not in str(path), "A bind path cannot contain commas")
    return "type=bind,source=" + str(path) + ",target=" + target


def prepare_data(path, image):
    path = Path(path)
    require(path.is_absolute() and not path.is_symlink() and path.resolve() == path,
            "Use a dedicated data directory without symlinks")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        fresh = False
    else:
        fresh = True
    identity = path.lstat()
    require(path.is_dir() and not path.is_symlink(), "Invalid data directory")
    mount = ["--mount", bind_arg(path, "/target")]
    if fresh:
        # The nonce proves that the daemon sees the very directory just created.
        marker = ".install-" + secrets.token_hex(16)
        with (path / marker).open("x"):
            pass
        if os.geteuid() == 0:
            fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                require(os.listdir(fd) == [marker] and os.path.samestat(identity, os.fstat(fd)),
                        "New data directory was replaced or populated")
                os.unlink(marker, dir_fd=fd)
                os.fchown(fd, 10001, 10001)
            finally:
                os.close(fd)
        else:
            isolated(image, "0:0", mount, """
                cd /target
                test "$(ls -A)" = "$1"
                test -f "$1"
                test ! -L "$1"
                rm -- "$1"
                test -z "$(ls -A)"
                chown -h 10001:10001 /target
            """, marker)
    isolated(image, "10001:10001", mount,
             'file=$(mktemp /target/.access.XXXXXXXX); rm -- "$file"')
    require(os.path.samestat(identity, path.lstat()), "Data directory changed during installation")


def isolated(image, user, mounts, script, *args):
    engine("run", "--rm", "--network", "none", "--pull", "never", "--user", user,
           "--entrypoint", "/bin/sh", *mounts, image, "-ec", script, "installer", *args)


def deliver_private(project, overlay, image):
    files = overlay["x-mega2-private"]
    config = overlay["volumes"]["mega2-config"]["name"]
    secret = overlay["volumes"]["mega2-secrets"]["name"]
    mounts = ["--mount", "type=volume,source=" + config + ",target=/config,volume-nocopy",
              "--mount", "type=volume,source=" + secret + ",target=/secrets,volume-nocopy"]
    targets = []
    for name, source in files.items():
        private_source(Path(source))
        require(name in ("config.gateway.toml", "mega2-push-token", "admin-token", "rustfs-secret"),
                "Unexpected private input")
        mounts.extend(["--mount", bind_arg(source, "/input/" + name) + ",readonly"])
        targets.append(("/config/" if name.endswith(".toml") else "/secrets/") + name)
    for name in (config, secret):
        require(name not in engine("volume", "ls", "-q").splitlines(), "Private volume collision")
        engine("volume", "create", "--label", PRIVATE_LABEL + "=" + project,
               "--label", PRIVATE_LABEL + ".name=" + name, name)
        labels = inspect_resource("volume", name)["Labels"]
        require(labels.get(PRIVATE_LABEL) == project and labels.get(PRIVATE_LABEL + ".name") == name,
                "Volume ownership mismatch")
    isolated(image, "0:0", mounts, """
        umask 077
        publish() {
            test -f "$1"
            test -s "$1"
            test ! -L "$1"
            install -o 10001 -g 10001 -m 0400 "$1" "$2.tmp"
            mv -T "$2.tmp" "$2"
        }
        test -z "$(ls -A /config)"
        test -z "$(ls -A /secrets)"
        publish /etc/mega2/config.toml /config/config.toml
        publish /etc/mega2/config-review.toml /config/config-review.toml
        for target do publish "/input/${target##*/}" "$target"; done
        chmod 0500 /config /secrets
        chown 10001:10001 /config /secrets
    """, *targets)
    readonly = ["--mount", mounts[1] + ",readonly", "--mount", mounts[3] + ",readonly"]
    isolated(image, "10001:10001", readonly, """
        for dir in /config /secrets; do test "$(stat -c %u:%g:%a "$dir")" = 10001:10001:500; done
        for f do
            test "$(stat -c %u:%g:%a "$f")" = 10001:10001:400
            test -s "$f"
            cat "$f" >/dev/null
        done
    """, "/config/config.toml", "/config/config-review.toml", *targets)



def project_container(project, service):
    ids = engine("ps", "-aq", "--no-trunc", "--filter", "label=com.docker.compose.project=" + project,
                 "--filter", "label=com.docker.compose.service=" + service,
                 "--filter", "label=com.docker.compose.oneoff=False").splitlines()
    if not ids:
        return None
    cid, = ids
    obj = inspect_resource("container", cid)
    require(obj["Id"] == cid, "Container identity changed")
    return obj


def mounted(config, service, target):
    mount, = (v for v in config["services"][service]["volumes"] if v["target"] == target)
    if mount["type"] == "volume":
        return "volume", config["volumes"][mount["source"]]["name"]
    require(mount["type"] == "bind", "Persistent storage required")
    return "bind", mount["source"]


def redis_state(config):
    project = config["name"]
    redis = project_container(project, "redis")
    postgres = project_container(project, "postgres")
    result = {}
    for service, obj, target in (("postgres", postgres, "/var/lib/postgresql"), ("redis", redis, "/data")):
        require(obj and obj["State"]["Running"] and obj["State"]["Health"]["Status"] == "healthy",
                "Start and verify PostgreSQL and persistent Redis before manual recovery")
        kind, source = mounted(config, service, target)
        mount, = (m for m in obj["Mounts"] if m["Destination"] == target)
        require(mount["Type"] == kind and mount["Name" if kind == "volume" else "Source"] == source
                and mount["RW"], "Persistent mount changed")
        if kind == "volume":
            labels = inspect_resource("volume", source)["Labels"] or {}
            require(labels.get("com.docker.compose.project") == project, "Unexpected volume owner")
        # Confirm that the jobs actually target this project's data plane.
        field = "MEGA_REDIS__URL" if service == "redis" else "MEGA_DATABASE__DB_URL"
        endpoint = env_of(config["services"]["mega2"])[field]
        require(endpoint == env_of(config["services"]["mega2-snowflake-cutover"])[field],
                "Application and migration endpoints differ")
        url = urllib.parse.urlsplit(endpoint)
        port = 6379 if service == "redis" else 5432
        require(url.path in (("", "/0") if service == "redis" else ("/mega2",)),
                "Check the selected database")
        if config["services"]["mega2"].get("network_mode") == "host":
            bindings = obj["NetworkSettings"]["Ports"][str(port) + "/tcp"]
            require(url.hostname == "127.0.0.1" and
                    {"HostIp": url.hostname, "HostPort": str(url.port)} in bindings,
                    "Use the running service ports for recovery")
        else:
            require((url.hostname, url.port) == (service, port), "Use project-local service addresses")
        result[service] = [obj["Id"], kind, source]
    cid = redis["Id"]
    for field, value in (("appendonly", "yes"), ("appendfsync", "always"), ("maxmemory-policy", "noeviction")):
        setting = engine("exec", cid, "redis-cli", "--raw", "CONFIG", "GET", field)
        require(setting.splitlines() == [field, value], "Redis must use AOF, always and noeviction")
    info = engine("exec", cid, "redis-cli", "--raw", "INFO", "server")
    result["run_id"] = re.search(r"^run_id:([a-f0-9]{40})$", info, re.M)[1]
    return result


def matches_generation(state, db_id, generation):
    cid = state["redis"][0]
    def read(*cmd):
        return engine("exec", cid, "redis-cli", "--raw", *cmd)
    return (read("GET", "mega2:snowflake:allocator_version:" + db_id) == "v2"
            and read("GET", "mega2:snowflake:generation:" + db_id) == generation
            and int(read("HLEN", "mega2:snowflake:hwm:v2")) >= 66)


def run_job(compose, project, service, image, *args):
    nonce = secrets.token_hex(16)
    label = "ai.gitmega.deploy-local.job=" + nonce
    def jobs():
        return engine("ps", "-aq", "--no-trunc", "--filter", "label=" + label).splitlines()
    require(not jobs(), "One-off job label collision")
    try:
        cid = compose("--profile", "upgrade", "run", "-d", "--no-deps", "--pull", "never",
                      "--label", label, service, *args)
        require(re.fullmatch("[0-9a-f]{64}", cid) and jobs() == [cid], "Unexpected one-off job")
        obj = inspect_resource("container", cid)
        require(obj["Image"] == image, "Job image mismatch")
        print(service, "image", image, flush=True)
        # A large retained volume can take much longer than a startup probe.
        status = subprocess.check_output([*_DOCKER, "wait", cid], text=True).strip()
        if status != "0" or inspect_resource("container", cid)["State"]["OOMKilled"]:
            # Only log known error codes. Never copy raw service output into the install log.
            logs = subprocess.check_output([*_DOCKER, "logs", "--tail", "100", cid],
                                           text=True, stderr=subprocess.STDOUT, timeout=30)
            codes = re.findall(r"\bsnowflake_(?:recovery_(?:bound|busy|app_clock|redis_clock)|"
                               r"history_bound_required|join_(?:generation|bound|leases|instance|rejected))\b", logs)
            reason = codes[-1] if codes else "exit " + status
            raise ValueError(f"{service} failed ({reason}). Verify the backup, writer shutdown and recovery bound.")
        return engine("logs", cid)
    finally:
        for cid in jobs():
            obj = inspect_resource("container", cid)
            labels = obj["Config"]["Labels"]
            require(obj["Id"] == cid and labels["com.docker.compose.project"] == project
                    and labels["com.docker.compose.service"] == service, "Unexpected job owner")
            require(not obj["State"]["Running"], "Job still active. Inspect it before retrying: " + cid)
            engine("rm", "-v", cid)
        require(not jobs(), "Job cleanup incomplete")


def prepare_stack(state, gateway, action, compose):
    root = Path(state)
    receipt = root / "snowflake.json"
    config = json.loads(compose("--profile", "upgrade", "config", "--format", "json"))
    project = config["name"]
    require(project == root.name, "Project scope changed before startup")
    services = config["services"]
    app = services["mega2"]
    migration, cutover = UPGRADE_SERVICES
    writers = [s for s in ("megaui-next", "megaui-collab", "mega2") if s in services]
    containers = engine("ps", "-aq", "--filter", "label=com.docker.compose.project=" + project)
    require(not engine("ps", "-q", "--filter", "label=com.docker.compose.project=" + project,
                       "--filter", "label=ai.gitmega.deploy-local.job"), "Wait for the active upgrade job")
    require(all(s in services for s in UPGRADE_SERVICES), "Use an updated template with upgrade jobs")
    image = app["image"]
    # The hold creates a distinct project-local :current tag for each service.
    # Compare the immutable IDs before delivering credentials or stopping writers.
    iid = inspect_resource("image", image)["Id"]
    require(all(inspect_resource("image", services[s]["image"])["Id"] == iid for s in UPGRADE_SERVICES),
            "Upgrade image mismatch")
    require(not services[migration].get("profiles") and services[cutover].get("profiles") == ["upgrade"],
            "Unexpected upgrade profile")
    through = os.environ.get("MEGA2_DEPLOY_RECOVER_THROUGH_MS", "")
    join = os.environ.get("MEGA2_DEPLOY_JOIN_GENERATION", "")
    require(not join or through, "Joining a generation requires an audited upper bound")
    fresh = action in ("create", "wipe") and not containers and not through
    if receipt.exists() and action != "wipe":
        fresh = False
    volumes = set(engine("volume", "ls", "-q").splitlines())
    for service, target in (("postgres", "/var/lib/postgresql"), ("redis", "/data"),
                            ("mega2", "/var/lib/mega2"), ("rustfs", "/data")):
        kind, source = mounted(config, service, target)
        if kind == "volume" and source in volumes:
            fresh = False
        if kind == "bind" and fresh and os.path.lexists(source):
            try:
                fresh = not any(Path(source).iterdir())
            except PermissionError:
                # The held-inode preflight may already have assigned this new
                # directory to the non-root writer. Verify emptiness read-only.
                if service not in ("rustfs", "mega2"):
                    raise ValueError(f"Cannot verify an empty {service} directory. Inspect its owner and history.") from None
                mount = ["--mount", bind_arg(source, "/target") + ",readonly"]
                isolated(iid, "10001:10001", mount, 'cd /target; contents=$(ls -A); test -z "$contents"')
    if gateway:
        require(inspect_resource("image", iid)["Config"]["User"] in ("10001", "10001:10001"),
                "Choose an image with non-root gateway support")
        # The transactional credential manager may adopt an existing generation.
        # Publish only its committed values, never preliminary wizard secrets.
        from deploy_local.py import secrets_mgr
        overlay = json.loads(Path(gateway).read_text())
        require(private_volumes(overlay) == private_volumes(config), "Private volume identity changed")
        actual = secrets_mgr.read_env(root / "mega2.env")
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            for name, key in (("rustfs-secret", "MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY"),
                              ("admin-token", "MEGA_OAUTH__INTERNAL_ADMIN_TOKEN")):
                if name in overlay["x-mega2-private"]:
                    source = Path(tmp) / name
                    source.write_text(actual[key] + "\n")
                    overlay["x-mega2-private"][name] = str(source)
            deliver_private(project, overlay, iid)
    kind, source = mounted(config, "mega2", "/var/lib/mega2")
    if app.get("network_mode") == "host":
        rustfs_kind, rustfs_source = mounted(config, "rustfs", "/data")
        if rustfs_kind == "bind":
            prepare_data(rustfs_source, iid)
        if kind == "bind":
            prepare_data(source, iid)
    if not fresh:
        # Check the live binding first. An unsafe or unverifiable generation
        # must still be fenced, even when the preflight itself fails.
        try:
            before = redis_state(config)
            if not through:
                require(receipt.is_file(), "Recovery receipt missing")
                record = json.loads(receipt.read_text())
                require(record["identity"]["postgres"] == before["postgres"],
                        "PostgreSQL container or data mount changed")
                require(record["identity"] == before and matches_generation(before, record["db"], record["generation"]),
                        "Redis identity or Snowflake generation changed")
        finally:
            if containers:
                compose("stop", *writers)
        require(redis_state(config) == before, "Backing service changed while stopping writers")
        if not through:
            require(matches_generation(before, record["db"], record["generation"]),
                    "Snowflake generation changed while stopping writers")
    if fresh:
        compose("up", "-d", "--wait", "--pull", "never", "--no-deps", "postgres", "redis")
        before = redis_state(config)
    if kind == "volume":
        if source in volumes:
            labels = inspect_resource("volume", source).get("Labels") or {}
            require(labels.get("com.docker.compose.project") == project, "Unexpected data volume owner")
        require(mounted(config, migration, "/var/lib/mega2") == (kind, source), "Wrong migration volume")
        run_job(compose, project, migration, iid)
    if fresh or through:
        args = ["service", "migrate", "--confirm-snowflake-cutover"]
        if through:
            args += ["--recover-snowflake-through", through]
        if join:
            args += ["--join-snowflake-generation", join]
        output = run_job(compose, project, cutover, iid, *args)
        match = re.search(r"^snowflake_db_id=([0-9a-f]+) snowflake_generation=([0-9a-f-]{36})$", output, re.M)
        require(match and matches_generation(before, match[1], match[2]), "Cutover receipt mismatch")
        record = {"identity": before, "db": match[1], "generation": match[2]}
    require(redis_state(config) == before, "Backing service changed during cutover")
    tmp = root / ("receipt-" + secrets.token_hex(16))
    tmp.write_text(json.dumps(record) + "\n")
    tmp.replace(receipt)
    compose("up", "-d", "--wait", "--pull", "never", "--no-deps", "rustfs")
    compose("up", "-d", "--wait", "--pull", "never", "--no-deps", "rustfs-init")
    require(redis_state(config) == before, "Redis identity changed before application startup")
    (root / "image.id").write_text(iid + "\n")
    return services


def verify_app(state, project):
    item = project_container(project, "mega2")
    require(item and item["Image"] == (Path(state) / "image.id").read_text().strip(),
            "Running application image mismatch")
    print("mega2 image", item["Image"])


def start_stack(state, project, action, gateway, up_pull, run_pull, *args):
    """Run the guarded Compose up in phases without reopening the image hold."""
    global _DOCKER
    os.umask(0o077)
    separator = args.index("--")
    cmd = args[:separator]
    up = args[separator + 1:]
    _DOCKER = cmd[:cmd.index("compose")]

    def compose(*argv):
        # Older Compose installations get pull_policy: never from the pin overlay.
        op = argv[2] if argv[0] == "--profile" else argv[0]
        if (op == "up" and up_pull != "1") or (op == "run" and run_pull != "1"):
            if "--pull" in argv:
                idx = argv.index("--pull")
                argv = (*argv[:idx], *argv[idx + 2:])
        return subprocess.check_output([*cmd, *argv], text=True, timeout=600).strip()

    try:
        require(Path(state).name == project and up[0] == "up" and up[-1] == "mega2",
                "Unexpected deployment scope")
        try:
            services = prepare_stack(state, gateway, action, compose)
            try:
                compose(*up)
                verify_app(state, project)
            except (OSError, ValueError, KeyError, subprocess.SubprocessError):
                compose("stop", "mega2")
                raise
            if "megaui-next" in services:
                # Keep the exited service and its command as evidence for status and update.
                compose("up", "--no-deps", "--force-recreate", "--pull", "never",
                        "--exit-code-from", "website-db-init", "website-db-init")
                compose("up", "-d", "--no-deps", "--wait", "--pull", "never", "megaui-collab", "megaui-next")
        finally:
            retire_private(project, Path(state) / "gateway.json")
    except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError) as error:
        return die(str(error) if type(error) is ValueError else "Deployment check failed: " + type(error).__name__)
    return 0
