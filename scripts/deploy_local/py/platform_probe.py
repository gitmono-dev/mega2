"""Local deployment preflight. Docker commands are argv arrays bound to one socket."""
import base64
import concurrent.futures
import errno
import hashlib
import http.client
import json
import os
import platform
import re
import secrets
import shlex
import shutil
import socket
import stat
import subprocess
import time
import urllib.parse
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath


class Refusal(ValueError):
    def __init__(self, code, message=""):
        self.code = code
        super().__init__(message or code)


def require(ok, message, code="PLATFORM_PREFLIGHT"):
    if not ok:
        raise Refusal(code, message)


def command(args, timeout=2, data=None, merge_stderr=False, volume_probe=False):
    env = {k: v for k, v in os.environ.items() if k not in ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_API_VERSION")}
    try:
        result = subprocess.run(args, input=data, text=True, capture_output=True,
                                timeout=timeout, env=env, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Refusal("PLATFORM_PREFLIGHT", "probe unavailable or timed out: " + args[0]) from exc
    if result.returncode:
        detail_raw = (result.stderr or "").strip()
        detail = detail_raw.lower()
        if volume_probe:
            for token, reason in (
                ("apparmor", "AppArmor denial"),
                ("relabel", "cannot relabel SELinux mount"),
                ("permission denied", "permission denied"),
                ("operation not permitted", "operation not permitted"),
            ):
                if token in detail:
                    raise Refusal("VOLUME_DENIED", reason)
        if "permission denied" in detail or "operation not permitted" in detail:
            raise Refusal("PLATFORM_PREFLIGHT", "Docker socket or engine permission denied: " + args[0])
        suffix = (": " + detail_raw) if detail_raw else ""
        raise Refusal("PLATFORM_PREFLIGHT", "probe failed: " + args[0] + suffix)
    out = result.stdout.strip()
    if merge_stderr and (result.stderr or "").strip():
        out = (out + "\n" + result.stderr.strip()).strip()
    return out


@dataclass(frozen=True)
class Snapshot:
    endpoint: str
    DaemonID: str
    ServerAPIVersion: str
    mode: str


def linux_mode(options):
    require(isinstance(options, list) and all(isinstance(x, str) for x in options),
            "missing SecurityOptions", "UNKNOWN_UID_MAP")
    modes = set()
    for item in options:
        name = item.split(",")[0].removeprefix("name=")
        if name in ("rootless", "userns") and "," not in item:
            modes.add(name)
        elif name not in ("apparmor", "seccomp", "selinux", "cgroupns", "no-new-privileges", "label") or re.search("userns|rootless|uid|gid|remap|subid", item, re.I):
            raise Refusal("UNKNOWN_UID_MAP", "unknown UID/GID mapping")
    require(len(modes) <= 1, "ambiguous user namespace", "UNKNOWN_UID_MAP")
    return "rootless" if "rootless" in modes else "userns-remap" if modes else "rootful"


def info_version(endpoint, daemon, timeout):
    # Docker CLI info omits the negotiated API header. Stay on the read-only /info route.
    require(timeout > 0, "engine timeout")
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(timeout)
        sock.connect(endpoint[len("unix://"):])
        sock.sendall(b"GET /info HTTP/1.1\r\nHost: docker\r\nConnection: close\r\n\r\n")
        with http.client.HTTPResponse(sock) as response:
            response.begin()
            require(response.status == 200 and json.loads(response.read(4194304)).get("ID") == daemon,
                    "DaemonID drift while reading API version", "ENGINE_DRIFT")
            return response.getheader("API-Version")


# A cached helper image must never force a network round trip, and a slow
# registry must not abort an otherwise healthy install.
PROBE_IMAGE = "busybox:1.36"
PULL_TIMEOUT = 45
ORB_DNS_ATTEMPTS = 3


class Engine:
    def __init__(self, run=command, system=None, environ=None, dry=False):
        self.run = run
        self.system = system or os.environ.get("MEGA2_DEPLOY_HOST_OS") or platform.system()
        self.env = dict(os.environ if environ is None else environ)
        self.dry = dry
        self.info = {}

    def snapshot(self):
        end = time.monotonic() + 20

        def query(*args):
            remaining = end - time.monotonic()
            require(remaining > 0, "engine timeout")
            value = self.run(["docker", *args], timeout=remaining)
            require(time.monotonic() < end, "engine timeout")
            return value

        require(self.system in ("Linux", "Darwin"), "unsupported host")
        endpoint = self._select_endpoint(query)
        require(re.fullmatch(r"unix:///(?!/)[^\s?#]+", endpoint), "unexpected remote engine", "REMOTE_ENGINE")
        info = json.loads(query("--host", endpoint, "info", "--format", "json"))
        require(info.get("OSType") == "linux", "Linux containers required")
        if self.system == "Darwin":
            require("orbstack" in info.get("OperatingSystem", "").lower(), "OrbStack required")
        daemon = info.get("ID")
        require(isinstance(daemon, str) and daemon.strip(), "missing DaemonID")
        mode = linux_mode(info.get("SecurityOptions"))
        api = info.get("ServerAPIVersion") or info.get("ApiVersion")
        if not api and not self.dry:
            api = query("--host", endpoint, "version", "--format", "{{.Server.APIVersion}}")
            info_check = json.loads(query("--host", endpoint, "info", "--format", "json"))
            require(info_check.get("ID") == daemon, "DaemonID drift while reading API version", "ENGINE_DRIFT")
            require(info_check.get("OSType") == "linux", "Linux containers required")
            require(linux_mode(info_check.get("SecurityOptions")) == mode,
                    "DaemonID drift while reading API version", "ENGINE_DRIFT")
        if not api and self.dry:
            api = info_version(endpoint, daemon, end - time.monotonic())
        require(time.monotonic() < end and re.fullmatch(r"\d+\.\d+", api or ""), "missing ServerAPIVersion")
        self.info = info
        return Snapshot(endpoint, daemon, api, mode)

    def _context_endpoint(self, query, name):
        rows = json.loads(query("context", "inspect", *([name] if name else [])))
        require(isinstance(rows, list) and len(rows) == 1, "ambiguous context")
        if name:
            require(rows[0].get("Name") == name, "Docker context mismatch")
        return rows[0]["Endpoints"]["docker"]["Host"]

    def _select_endpoint(self, query):
        # The Docker CLI lets an explicit DOCKER_CONTEXT override DOCKER_HOST.
        # Picking one silently can retarget a live install, so both selectors
        # are always resolved and any disagreement fails closed.
        docker_host = self.env.get("DOCKER_HOST")
        context = self.env.get("DOCKER_CONTEXT")
        if docker_host and not context:
            return docker_host
        context_endpoint = self._context_endpoint(query, context)
        if not docker_host:
            return context_endpoint
        if context_endpoint != docker_host:
            raise Refusal(
                "ENGINE_SELECTOR_CONFLICT",
                f"DOCKER_HOST={docker_host} and DOCKER_CONTEXT={context} resolve to different endpoints "
                f"({context_endpoint}); unset one of them and start a fresh preflight",
            )
        return docker_host

    def check(self, snap):
        require(not self.dry and self.snapshot() == snap, "dry-run or Docker endpoint/DaemonID drift", "ENGINE_DRIFT")
        return ["docker", "--host", snap.endpoint]

    def mutate(self, snap, args, timeout=30):
        return self.run(self.check(snap) + args, timeout=timeout)

    def mutate_volume(self, snap, args, timeout=30):
        # check() raises ENGINE_DRIFT before the container starts. Volume stderr
        # mapping must not see that exception, or drift becomes VOLUME_DENIED.
        cmd = self.check(snap) + args
        if self.run is command:
            return self.run(cmd, timeout=timeout, volume_probe=True)
        return self.run(cmd, timeout=timeout)

    def _resolved_pull_policy(self, pull_policy=None, default="missing"):
        if pull_policy in ("always", "missing", "never"):
            return pull_policy
        env_policy = self.env.get("MEGA2_DEPLOY_PULL_POLICY")
        if env_policy in ("always", "missing", "never"):
            return env_policy
        return default

    def _missing_image(self, exc):
        text = str(exc).lower()
        return any(token in text for token in ("no such image", "no such object", "not found", "missing locally"))

    def _ensure_probe_image(self, snap, image=PROBE_IMAGE, pull_policy=None):
        policy = self._resolved_pull_policy(pull_policy)
        present = False
        try:
            self.mutate(snap, ["image", "inspect", image])
            present = True
        except Refusal as exc:
            if exc.code == "ENGINE_DRIFT":
                raise
            if not self._missing_image(exc):
                raise
        if present and policy != "always":
            return
        if not present and policy == "never":
            raise Refusal(
                "PLATFORM_PREFLIGHT",
                f"probe image {image} is missing locally (pull policy is never); run: docker pull {image}",
            )
        try:
            self.mutate(snap, ["pull", image], timeout=PULL_TIMEOUT)
        except Refusal as exc:
            if exc.code == "ENGINE_DRIFT":
                raise
            raise Refusal(
                "PLATFORM_PREFLIGHT",
                f"failed to pull probe image {image}; preload it with: docker pull {image}",
            ) from exc

    def _orb_dns_check(self, snap, cid, host):
        # Resolve from inside the probe container: that is the namespace the
        # stack itself will use, and the first answer can lag behind OrbStack.
        last = None
        for attempt in range(ORB_DNS_ATTEMPTS):
            try:
                self.mutate(snap, ["exec", cid, "nslookup", host])
                return
            except Refusal as exc:
                if exc.code == "ENGINE_DRIFT":
                    raise
                last = exc
                if attempt + 1 < ORB_DNS_ATTEMPTS:
                    time.sleep(1)
        raise Refusal(
            "PLATFORM_PREFLIGHT",
            f"OrbStack DNS failed for {host} inside the probe container after {ORB_DNS_ATTEMPTS} attempts: {last}",
        )

    def preflight(self, expected=None):
        snap = self.snapshot()
        require(expected is None or expected == snap, "engine drift before preflight", "ENGINE_DRIFT")
        if self.system == "Darwin" and not self.dry:
            status = self.run(["orbctl", "status"], timeout=2)
            require(re.fullmatch(r"(?:OrbStack is |Status:\s*)?running\.?", status.strip(), re.I), "OrbStack not running")
            self._ensure_probe_image(snap, PROBE_IMAGE)
            name = "mega2-orb-probe-" + secrets.token_hex(6)
            try:
                cid = self.mutate(snap, ["run", "--pull=never", "--rm", "-d", "--name", name,
                                         PROBE_IMAGE, "sleep", "45"])
            except Refusal as exc:
                if exc.code == "ENGINE_DRIFT":
                    raise
                raise Refusal(
                    "PLATFORM_PREFLIGHT",
                    f"probe container {PROBE_IMAGE} failed to start; ensure {PROBE_IMAGE} is available (docker pull {PROBE_IMAGE})",
                ) from exc
            require(cid and not cid.startswith("-"), "probe did not start")
            try:
                self._orb_dns_check(snap, cid, name + ".orb.local")
            finally:
                self.mutate(snap, ["rm", "-f", cid])
        return snap


COMPOSE_SAMPLE = """services:
  probe:
    image: busybox
    env_file: [/dev/null]
    environment: {BAD: bad}
    pull_policy: always
---
services:
  probe:
    env_file: !override []
    environment: !override {}
    pull_policy: never
"""

# Separate from COMPOSE_SAMPLE: this file is only used to ask Compose what it
# would pull. It is never started.
PULL_OVERRIDE_SAMPLE = """services:
  probe:
    image: busybox:1.36
    pull_policy: never
"""


def _resolved_compose_pull_policy(pull_policy=None):
    if pull_policy in ("always", "missing", "never"):
        return pull_policy
    for key in ("DEPLOY_PULL_POLICY", "MEGA2_DEPLOY_PULL_POLICY"):
        value = os.environ.get(key)
        if value in ("always", "missing", "never"):
            return value
    return "always"


def _planned_pull_overrides_never(probe):
    """Non-destructive check that CLI `--pull always` beats service `pull_policy: never`.

    `docker compose --dry-run up --no-start` prints the planned actions and does not
    create containers. A planned `Pulling` line is the evidence the CLI flag wins.
    Callers invoke this only after `up --help` advertises `--dry-run`.
    A timeout is unconfirmed rather than an install abort: the probe may contact a
    registry, and a hung registry must not block a local-only install.
    """
    try:
        text = probe(
            "--dry-run", "-p", "dl59pullprobe", "-f", "-", "up", "--no-start", "--pull", "always",
            data=PULL_OVERRIDE_SAMPLE,
            merge_stderr=True,
            timeout_cap=8.0,
        )
    except Refusal as exc:
        parts = [str(exc)]
        cause = exc.__cause__
        if cause is not None:
            for attr in ("stdout", "output", "stderr"):
                chunk = getattr(cause, attr, None)
                if isinstance(chunk, bytes):
                    parts.append(chunk.decode("utf-8", errors="replace"))
                elif isinstance(chunk, str):
                    parts.append(chunk)
        text = "\n".join(parts)
    return bool(re.search(r"(?i)\bpulling\b", text or ""))


def compose_caps(run=command, prefix=("docker", "compose"), pull_policy=None):
    end = time.monotonic() + 12.0

    def probe(*args, data=None, merge_stderr=False, timeout_cap=None):
        remaining = end - time.monotonic()
        require(remaining > 0, "Compose timeout")
        timeout = remaining if timeout_cap is None else min(remaining, timeout_cap)
        try:
            return run([*prefix, *args], timeout=timeout, data=data, merge_stderr=merge_stderr)
        except TypeError:
            return run([*prefix, *args], timeout=timeout, data=data)

    try:
        version = probe("version", "--short").strip().lstrip("v")
    except Refusal as exc:
        if exc.code == "PLATFORM_PREFLIGHT" and "timed out" not in str(exc) and "unavailable" not in str(exc):
            raise Refusal("COMPOSE_UNSUPPORTED", f"Compose version check failed: {exc}") from exc
        raise
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:[-+]desktop[.\d-]+|\+\S+)?", version)
    require(match and tuple(map(int, match.groups())) >= (2, 24, 4), "Compose >= 2.24.4 required", "COMPOSE_UNSUPPORTED")
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        jobs = {name: pool.submit(probe, name, "--help") for name in ("pull", "up", "run")}
        try:
            rendered = json.loads(
                probe("-p", "dlprobe", "-f", "-", "config", "--format", "json",
                      "--no-env-resolution", data=COMPOSE_SAMPLE)
            )["services"]["probe"]
        except Refusal as exc:
            if exc.code == "PLATFORM_PREFLIGHT" and "timed out" not in str(exc) and "unavailable" not in str(exc):
                raise Refusal("COMPOSE_UNSUPPORTED", f"Compose override probe failed: {exc}") from exc
            raise
        require(
            rendered.get("pull_policy") == "never" and not rendered.get("env_file")
            and not rendered.get("environment"),
            "Compose override failed",
            "COMPOSE_UNSUPPORTED",
        )
        help_text = {name: job.result() for name, job in jobs.items()}
    require(time.monotonic() < end, "Compose timeout")
    caps = {
        "version": version,
        "override": True,
        "pull_policy": "never",
        "policy": "--policy" in help_text["pull"],
    }
    for action in ("up", "run"):
        text = help_text[action]
        caps[action] = {
            "pull": bool(re.search(r"--pull\b(?:(?!--).)*\bnever\b", text, re.S)),
            "no_start": "--no-start" in text,
            "no_deps": "--no-deps" in text,
        }
    # Help text only proves the flag exists. When dry-run is advertised, confirm
    # that `--pull always` actually schedules a pull over `pull_policy: never`.
    # `never` must not contact a registry, so the dry-run pull probe is skipped.
    caps["pull_override"] = False
    policy = _resolved_compose_pull_policy(pull_policy)
    if policy != "never" and caps["up"]["pull"] and "--dry-run" in help_text["up"]:
        caps["pull_override"] = _planned_pull_overrides_never(probe)
    return caps


def local_args(caps, action, args):
    require(caps["pull_policy"] == "never" and action in ("up", "run"), "unsafe local pull policy")
    result = ["--pull", "never"] if caps[action]["pull"] else []
    it = iter(args)
    for arg in it:
        if arg == "--pull":
            require(next(it, "") in ("always", "missing", "never"), "invalid pull flag")
        elif not arg.startswith("--pull="):
            result.append(arg)
    return result


def warnings(access, which=shutil.which):
    require(access in ("external", "local"), "invalid access scope")
    return ["diagnostics degraded: " + name for name in ("ip", "ifconfig", "ss", "lsof")
            if access == "external" and not which(name)]


def budget(chunk, working, generation, available, free):
    require(
        available
        and all(type(n) is int and n > 0 for n in (chunk, working, generation))
        and all(type(n) is int for n in available)
        and type(free) is int and free >= 0,
        "missing or invalid resource measurement",
    )
    ram, disk = 2 * (chunk + working), 2 * generation
    require(min(available) >= ram, "insufficient RAM for simultaneous generations", "RESOURCE_EXHAUSTED")
    require(free >= disk, "insufficient disk for simultaneous generations", "RESOURCE_EXHAUSTED")
    return ram, disk


def _missing_path(exc):
    return isinstance(exc, FileNotFoundError) or getattr(exc, "errno", None) in (errno.ENOENT, errno.ENOTDIR)


def storage_free_bytes(paths, stat=None, usage=None):
    """Free bytes on each distinct backing filesystem of the active storage paths.

    Production always measures the real disk. Simulated measurements belong in
    injected `stat` and `usage` callables used by tests. Ascend to a parent only
    when a path component is genuinely absent. An existing target whose stat or
    usage fails is refused before install.lock.
    """
    stat = os.stat if stat is None else stat
    usage = shutil.disk_usage if usage is None else usage
    require(isinstance(paths, list) and paths, "missing storage")
    groups = {}
    for raw in paths:
        require(isinstance(raw, str) and raw.strip(), "missing storage")
        cursor = Path(raw)
        if not cursor.is_absolute():
            cursor = Path(os.path.abspath(raw))
        matched = None
        while True:
            try:
                st = stat(cursor)
            except OSError as exc:
                if _missing_path(exc) and cursor != cursor.parent:
                    cursor = cursor.parent
                    continue
                raise Refusal("PLATFORM_PREFLIGHT", "storage filesystem measurement unavailable") from exc
            try:
                free = usage(cursor).free
            except OSError as exc:
                raise Refusal("PLATFORM_PREFLIGHT", "storage filesystem measurement unavailable") from exc
            matched = (int(st.st_dev), int(free))
            break
        require(matched is not None, "unresolved storage filesystem")
        dev, free = matched
        if dev in groups:
            groups[dev] = min(groups[dev], free)
        else:
            groups[dev] = free
    require(groups, "missing storage filesystem")
    return list(groups.values())


def _storage_paths(request):
    paths = request.get("storages")
    if not paths:
        one = request.get("storage")
        paths = [one] if isinstance(one, str) and one else []
    require(isinstance(paths, list) and paths and all(isinstance(item, str) and item for item in paths), "missing storage")
    return paths


def cgroup_remaining(root=Path("/sys/fs/cgroup"), membership=Path("/proc/self/cgroup")):
    limits = []
    try:
        lines = membership.read_text().splitlines()
    except OSError as exc:
        raise Refusal("PLATFORM_PREFLIGHT", "cgroup membership unavailable") from exc
    v1_memory = any("memory" in row.split(":", 2)[1].split(",")
                    for row in lines if row.count(":") >= 2)
    saw_memory = False
    for line in lines:
        if not line.strip():
            continue
        try:
            _, controllers, directory = line.split(":", 2)
        except ValueError as exc:
            raise Refusal("PLATFORM_PREFLIGHT", "unknown cgroup membership") from exc
        if controllers and "memory" not in controllers.split(","):
            continue
        saw_memory = True
        base = root / "memory" if controllers else root
        cap, usage = ("memory.limit_in_bytes", "memory.usage_in_bytes") if controllers else ("memory.max", "memory.current")
        require(".." not in Path(directory).parts, "unknown cgroup path")
        if not controllers and (root / "unified").is_dir() and not (root / "cgroup.controllers").exists():
            base = root / "unified"
        current = base / directory.lstrip("/")
        require(current.exists() and current.is_dir(), "unresolved cgroup membership")
        # A hybrid host may delegate memory exclusively to the v1 tree.
        if not controllers and v1_memory and not (current / cap).exists():
            continue
        measured = False
        while True:
            cap_path = current / cap
            usage_path = current / usage
            if cap_path.exists():
                try:
                    limit = cap_path.read_text().strip()
                except OSError as exc:
                    raise Refusal("PLATFORM_PREFLIGHT", "cgroup memory measurement unavailable") from exc
                measured = True
                if limit != "max":
                    try:
                        used = usage_path.read_text().strip()
                    except OSError as exc:
                        raise Refusal("PLATFORM_PREFLIGHT", "cgroup memory measurement unavailable") from exc
                    limits.append(int(limit) - int(used))
            elif current == base / directory.lstrip("/"):
                # The unified hierarchy root may omit memory.max. That is an
                # unconstrained root, not a missing nested counter.
                membership = directory.strip("/")
                if not membership and current == base:
                    measured = True
                else:
                    raise Refusal("PLATFORM_PREFLIGHT", "unresolved cgroup memory measurement")
            if current == base:
                break
            current = current.parent
        require(measured or not (base / directory.lstrip("/")).exists(), "unresolved cgroup memory measurement")
    if lines and not saw_memory:
        # Confirmed inactive memory controller: no remaining-memory constraint.
        return []
    return limits


def host_memory(engine):
    if engine.system == "Darwin":
        stats = engine.run(["vm_stat"], timeout=2)
        page = int(re.search(r"page size of (\d+)", stats)[1])
        pages = re.findall(r"Pages (?:free|inactive|speculative):\s+(\d+)", stats)
        return [page * sum(map(int, pages))]
    mem = Path("/proc/meminfo").read_text()
    return [1024 * int(re.search(r"MemAvailable:\s+(\d+)", mem)[1]), *cgroup_remaining()]


def digests(top, body, target):
    digest = r"sha256:[a-f0-9]{64}"
    require(isinstance(top, str) and re.fullmatch(digest, top), "invalid manifest digest")
    if "manifests" not in body:
        require("config" in body and "layers" in body, "unknown manifest")
        return {"index": None, "platform": top}
    parts = target.split("/")
    choices = []
    for item in body["manifests"]:
        spec = item.get("platform", {})
        if [spec.get("os"), spec.get("architecture")] == parts[:2] and (len(parts) == 2 or spec.get("variant") == parts[2]):
            choices.append(item["digest"])
    require(len(choices) == 1 and re.fullmatch(digest, choices[0]), "missing or ambiguous platform digest")
    return {"index": top, "platform": choices[0]}


def _fetch_bearer_token(challenge, basic_auth):
    params = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
    realm = params.get("realm", "")
    parsed = urllib.parse.urlsplit(realm)
    require(parsed.scheme == "https" and parsed.netloc, "insecure auth realm")
    query = urllib.parse.urlencode({k: params[k] for k in ("service", "scope") if k in params})
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}" + (f"&{query}" if query else "")
    elif query:
        path = f"{path}?{query}"
    headers = {}
    if basic_auth:
        headers["Authorization"] = basic_auth
    conn = http.client.HTTPSConnection(parsed.netloc, timeout=5)
    try:
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        require(resp.status == 200, "bearer token unavailable")
        payload = json.loads(resp.read(1048576))
        token = payload.get("token") or payload.get("access_token")
        require(isinstance(token, str) and token, "missing bearer token")
        return token
    finally:
        conn.close()


def registry_manifest(image):
    # HTTPS only. Never forward credentials on redirects or print response headers.
    host, _, name = image.partition("/")
    if not name or not ("." in host or ":" in host or host == "localhost"):
        host, name = "docker.io", image
    require(re.fullmatch(r"[a-z0-9.-]+(?::[0-9]+)?", host), "invalid registry")
    hub = host in ("docker.io", "registry-1.docker.io")
    if hub and "/" not in name:
        name = "library/" + name
    if "@" in name:
        repo, tag = name.split("@", 1)
    else:
        repo, _, tag = name.partition(":")
    require(re.fullmatch(r"[a-z0-9_/-][a-z0-9._/-]*", repo) and ".." not in repo and
            re.fullmatch(r"[\w.:-]*", tag), "invalid reference")
    cfg = Path(os.environ.get("DOCKER_CONFIG", Path.home() / ".docker")) / "config.json"
    headers = {"Accept": ", ".join("application/" + part for part in (
        "vnd.oci.image.index.v1+json", "vnd.oci.image.manifest.v1+json",
        "vnd.docker.distribution.manifest.list.v2+json", "vnd.docker.distribution.manifest.v2+json"))}
    basic_auth = None
    if cfg.is_file():
        auths = json.loads(cfg.read_text()).get("auths", {})
        for key in ([host, "https://index.docker.io/v1/"] if hub else [host, "https://" + host]):
            token = auths.get(key, {}).get("auth")
            if token:
                base64.b64decode(token, validate=True)
                basic_auth = "Basic " + token
                headers["Authorization"] = basic_auth
                break
    reg_host = "registry-1.docker.io" if hub else host
    conn = http.client.HTTPSConnection(reg_host, timeout=5)
    try:
        conn.request("GET", f"/v2/{repo}/manifests/{tag or 'latest'}", headers=headers)
        response = conn.getresponse()
        if response.status == 401 and (response.getheader("WWW-Authenticate") or "").startswith("Bearer "):
            challenge = response.getheader("WWW-Authenticate")
            response.read()
            conn.close()
            bearer = _fetch_bearer_token(challenge, basic_auth)
            conn = http.client.HTTPSConnection(reg_host, timeout=5)
            req_headers = dict(headers)
            req_headers["Authorization"] = "Bearer " + bearer
            conn.request("GET", f"/v2/{repo}/manifests/{tag or 'latest'}", headers=req_headers)
            response = conn.getresponse()
        require(response.status == 200, "registry manifest unavailable")
        raw = response.read(8388609)
        actual = "sha256:" + hashlib.sha256(raw).hexdigest()
        require(len(raw) <= 8388608 and response.getheader("Docker-Content-Digest", actual) == actual,
                "manifest integrity failure")
        return actual, json.loads(raw)
    finally:
        conn.close()


def resolve_image(image, target, run=command, registry=registry_manifest):
    require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_./:@-]*", image), "invalid image")
    for source in ("buildx", "manifest", "registry"):
        try:
            if source == "buildx":
                prefix = ["docker", "buildx", "imagetools", "inspect"]
                text = run(prefix + [image], timeout=5)
                match = re.search(r"(?m)^Digest:\s+(sha256:[0-9a-f]{64})$", text)
                require(match, "no digest")
                top = match[1]
                pinned = image.split("@")[0] + "@" + top
                body = json.loads(run(prefix + ["--raw", pinned], timeout=5))
            elif source == "manifest":
                detail = json.loads(run(["docker", "manifest", "inspect", "--verbose", image], timeout=5))
                if isinstance(detail, list):
                    # CLI omits the parent descriptor for an index. Never hash reformatted JSON.
                    require("@sha256:" in image, "need authoritative index digest")
                    top = image.split("@")[1]
                    body = {"manifests": [item["Descriptor"] for item in detail]}
                else:
                    top = detail["Descriptor"]["digest"]
                    body = detail.get("SchemaV2Manifest") or detail["OCIManifest"]
            else:
                top, body = registry(image)
            require("@" not in image or image.split("@")[1] == top, "image digest mismatch")
            return dict(digests(top, body, target), resolver=source)
        except (OSError, ValueError, TypeError, KeyError, http.client.HTTPException):
            continue
    raise Refusal("PLATFORM_PREFLIGHT", "online pull blocked: no immutable digest resolver")


def _image_present(engine, snap, image):
    """True when the engine already has this exact reference. Never pulls."""
    try:
        engine.mutate(snap, ["image", "inspect", image], timeout=5)
        return True
    except Refusal as exc:
        if exc.code == "ENGINE_DRIFT":
            raise
        if engine._missing_image(exc):
            return False
        raise


def _images_to_resolve(engine, snap, images, policy):
    """`always` resolves every image. `missing` resolves only images absent locally.

    A tag that exists locally — unpublished `dev-local` or a locally rebuilt
    remote tag — is never sent to a registry and therefore cannot be repinned.
    """
    require(policy in ("always", "missing", "never"), "invalid pull policy")
    if policy == "never":
        return []
    if policy == "always":
        return list(images)
    absent = []
    for image in images:
        if not _image_present(engine, snap, image):
            absent.append(image)
    return absent


def resources(engine, request):
    snap = engine.snapshot()
    # Standalone callers may start here. The wizard already selected its daemon.
    expected = Snapshot(**request["engine"]) if "engine" in request else snap
    require(snap == expected, "engine drift before resource checks", "ENGINE_DRIFT")
    if engine.dry:
        return {"engine": asdict(snap), "deferred": ["compose", "resources", "containers"]}
    policy = request.get("pull_policy") or ("always" if request.get("online") else "never")
    caps = compose_caps(engine.run, ["docker", "--host", snap.endpoint, "compose"], pull_policy=policy)
    limits = host_memory(engine)
    notices = warnings(request.get("access.scope", "local"))
    if engine.system == "Darwin":
        status = engine.run(["orbctl", "status"], timeout=2)
        require(re.fullmatch(r"(?:OrbStack is |Status:\s*)?running\.?", status.strip(), re.I), "OrbStack not running")
        # Docker-only installations need not have an orbctl Linux machine.
        try:
            vm = engine.run(["orbctl", "run", "cat", "/proc/meminfo"], timeout=2)
        except Refusal as exc:
            if exc.code != "PLATFORM_PREFLIGHT":
                raise
            notices.append("OrbStack machine memory unavailable; using host availability and Docker MemTotal")
        else:
            available = re.search(r"(?m)^MemAvailable:\s+(\d+)\s+kB\s*$", vm)
            require(available, "invalid OrbStack memory measurement")
            limits.append(1024 * int(available[1]))
    require("MemTotal" in engine.info, "missing engine memory")
    limits.append(engine.info["MemTotal"])
    paths = _storage_paths(request)
    # Enforce the two-generation disk budget on every distinct filesystem before
    # any caller creates install.lock. One spacious disk must not hide another.
    for free in storage_free_bytes(paths):
        ram, disk = budget(request["oci.max_upload_chunk_bytes"], request["working_bytes"],
                           request["generation_bytes"], limits, free)
    result = {
        "engine": asdict(snap),
        "ram_bytes": ram,
        "disk_bytes": disk,
        "storage_filesystems": len(storage_free_bytes(paths)),
        "warnings": notices,
        "compose": caps,
    }
    if request.get("online"):
        require(request.get("images"), "no images to resolve")
        selected = _images_to_resolve(engine, snap, request["images"], policy)
        if selected:
            result["digests"] = {image: resolve_image(image, request["platform"], engine.run) for image in selected}
        else:
            result["digests"] = {}
        result["local_images"] = [image for image in request["images"] if image not in result["digests"]]
    if request.get("online") and policy == "always":
        engine.preflight(expected=expected)
    return result


def _security_names(engine):
    info = getattr(engine, "info", None) or {}
    options = info.get("SecurityOptions") if isinstance(info, dict) else None
    names = set()
    if isinstance(options, list):
        for item in options:
            if isinstance(item, str) and item:
                names.add(item.split(",")[0].removeprefix("name="))
    return names


def _selinux_enforcing(engine, selinux_path):
    if engine.system != "Linux":
        return False
    host_mode = None
    try:
        if selinux_path.exists():
            host_mode = selinux_path.read_text().strip()
    except OSError:
        host_mode = None
    if host_mode == "1":
        return True
    if host_mode == "0":
        return False
    return "selinux" in _security_names(engine)


def _mac_policy_enabled(engine):
    names = _security_names(engine)
    return "apparmor" in names or "selinux" in names


_AUDIT_LOGS = (
    Path("/var/log/audit/audit.log"),
    Path("/var/log/kern.log"),
    Path("/var/log/syslog"),
)


def _host_audit_readable():
    for log_path in _AUDIT_LOGS:
        try:
            if log_path.is_file() and os.access(log_path, os.R_OK):
                return True
        except OSError:
            continue
    return False


def _default_audit_reader():
    chunks = []
    for log_path in _AUDIT_LOGS:
        try:
            if log_path.is_file() and os.access(log_path, os.R_OK):
                with log_path.open("rb") as fh:
                    fh.seek(0, os.SEEK_END)
                    size = fh.tell()
                    fh.seek(max(0, size - 65536))
                    chunks.append(fh.read().decode("utf-8", "replace"))
        except OSError:
            continue
    return "\n".join(chunks)


def _audit_snapshot(audit_reader):
    """Return {ok, text}. ok is false when the log cannot be read at all."""
    if audit_reader is None:
        if not _host_audit_readable():
            return {"ok": False, "text": ""}
        return {"ok": True, "text": _default_audit_reader() or ""}
    try:
        text = audit_reader()
    except OSError:
        return {"ok": False, "text": ""}
    if text is None:
        return {"ok": False, "text": ""}
    return {"ok": True, "text": text}


def _audit_delta(before, after):
    if not after.get("ok"):
        return None
    older = before.get("text") or ""
    newer = after.get("text") or ""
    if newer.startswith(older):
        return newer[len(older):]
    seen = set(older.splitlines())
    return "\n".join(line for line in newer.splitlines() if line not in seen)


def _audit_field(line, name):
    match = re.search(r'\b' + re.escape(name) + r'="([^"]*)"', line, re.I)
    return match.group(1) if match else ""


def _denial_tied_to_probe(line, path):
    """Attribute a denial only when the audit line names this probe path.

    A docker profile or helper command alone is not enough: a concurrent
    unrelated denial can share that profile. SELinux AVC lines often record
    only the basename and `comm="mktemp"`.
    """
    path_s = str(path).rstrip("/")
    if not path_s:
        return False
    aliases = {path_s}
    try:
        aliases.add(os.path.realpath(path_s).rstrip("/"))
    except OSError:
        pass
    named = _audit_field(line, "name")
    if (re.search(r'apparmor\s*=\s*"?DENIED"?', line, re.I)
            and re.fullmatch(r"/probe/(?:[^/]+/)*\.dl-write\.[A-Za-z0-9]+(?:/[ab])?/?", named)
            and _audit_field(line, "comm") in {"", "mktemp", "busybox", "sh", "mv", "rm", "rmdir"}):
        return True
    base = Path(path_s).name
    if named and (named == base or any(named == alias or named.startswith(alias + "/") for alias in aliases)):
        comm = _audit_field(line, "comm")
        if named == base and comm and comm not in {"mktemp", "busybox", "probe", "sh"}:
            return False
        return True
    return False


def confirmed_mac_denial(engine, path, before, audit_reader=None):
    """Match only audit lines written after `before` and tied to this probe."""
    if engine.system != "Linux":
        return None
    after = _audit_snapshot(audit_reader)
    fresh = _audit_delta(before, after)
    if not fresh:
        return None
    for line in fresh.splitlines():
        if not _denial_tied_to_probe(line, path):
            continue
        if re.search(r'apparmor\s*=\s*"?DENIED"?', line, re.I):
            return "AppArmor denial confirmed in host audit logs"
        if re.search(r"avc:\s+denied", line, re.I):
            return "SELinux AVC denial confirmed in host audit logs"
    return None


TARGETS = {
    "postgres": "/var/lib/postgresql",
    "rustfs": "/data",
    "redis": "/data",
    "mega2": "/var/lib/mega2",
    "mega2-data-migrate": "/var/lib/mega2",
}
_MEGA2_DATA_CO_OWNERS = frozenset(("mega2", "mega2-data-migrate"))

# The directory itself is a system tree. A dedicated subdirectory is not.
_BLOCKED_EXACT = {
    "/var/lib", "/var/log", "/var/cache", "/var/spool", "/private/var",
    "/private/var/lib", "/private/var/log", "/private/var/cache", "/private/var/spool",
}

_STOP_CODES = {"ENGINE_DRIFT", "DRY_RUN_FORBIDDEN", "UNKNOWN_UID_MAP", "REMOTE_ENGINE", "ENGINE_SELECTOR_CONFLICT"}


def _reraise_stop(exc):
    if isinstance(exc, Refusal) and exc.code in _STOP_CODES:
        raise exc


def numeric(value):
    require(not isinstance(value, bool) and re.fullmatch(r"\d+", str(value)), "invalid numeric ID")
    number = int(value)
    require(0 <= number < 2**32, "ID out of range")
    return number


def first_word(value):
    words = shlex.split(value) if isinstance(value, str) else value
    return Path(words[0]).name if words else ""


_REDIS_AOF_GUARD_SCRIPT = (
    'if { [ -e dump.rdb ] || [ -e appendonlydir ]; } && [ ! -s appendonlydir/appendonly.aof.manifest ]; then\n'
    '  echo "Redis AOF manifest missing. Stop writers and convert the existing RDB online first (docs/deployment.md)." >&2\n'
    '  exit 1\n'
    'fi\n'
    'exec docker-entrypoint.sh redis-server --appendonly yes --appendfsync always --maxmemory-policy noeviction'
)


def identity(role, service, config, lookup):
    require(role in TARGETS and service.get("userns_mode") in (None, ""), "unsupported role or user namespace")
    user = service.get("user")
    user = str(config.get("User") or "0:0") if user in (None, "") else str(user)
    entry = service.get("entrypoint")
    entry = first_word(config.get("Entrypoint") if entry is None else entry)
    cmd = service.get("command")
    cmd = first_word(config.get("Cmd") if cmd is None else cmd)

    def resolve(spec):
        if re.fullmatch(r"\d+:\d+", spec):
            uid, gid = map(numeric, spec.split(":"))
            return uid, gid, []
        require(lookup and re.fullmatch(r"[\w.-]+(?::[\w.-]+)?", spec), "unknown account")
        return lookup(spec)

    uid, gid, groups = resolve(user)
    if uid == 0 and role in ("postgres", "redis"):
        expected = "postgres" if role == "postgres" else "redis-server"
        allowed_cmd = cmd == expected or cmd.startswith("-")
        if not allowed_cmd and role == "redis":
            raw_cmd = service.get("command")
            if raw_cmd is None:
                raw_cmd = config.get("Cmd")
            cmd_words = shlex.split(raw_cmd) if isinstance(raw_cmd, str) else list(raw_cmd or [])
            allowed_cmd = (
                len(cmd_words) == 3
                and Path(cmd_words[0]).name == "sh"
                and cmd_words[1] == "-ec"
                and cmd_words[2].strip() == _REDIS_AOF_GUARD_SCRIPT
            )
        require(entry in ("docker-entrypoint.sh", "entrypoint.sh") and allowed_cmd,
                "unverified privilege drop")
        uid, gid, groups = resolve(role)
        require(uid != 0, "privilege drop failed")
    elif uid == 0 and role == "mega2-data-migrate":
        raw_cmd = service.get("command")
        if raw_cmd is None:
            raw_cmd = config.get("Cmd")
        cmd_words = shlex.split(raw_cmd) if isinstance(raw_cmd, str) else list(raw_cmd or [])
        require(
            entry == "sh"
            and len(cmd_words) == 2
            and cmd_words[0] == "-ec"
            and cmd_words[1] == "find /var/lib/mega2 -uid 0 -exec chown -h 10001:10001 {} +",
            "unknown root entrypoint",
        )
    elif uid == 0:
        require(entry in ("", role), "unknown root entrypoint")
    extra = set(map(numeric, groups))
    for group in service.get("group_add", []):
        extra.add(numeric(group) if str(group).isdigit() else numeric(resolve(f"{uid}:{group}")[1]))
    return numeric(uid), numeric(gid), tuple(sorted(extra - {gid}))


def mapped(mode, table, value):
    rows = [tuple(map(int, line.split())) for line in table.strip().splitlines()]
    require(rows and all(len(row) == 3 and min(row) >= 0 and row[2] > 0 and max(row[:2]) + row[2] <= 2**32 - 1
                         for row in rows), "invalid namespace ranges", "UNKNOWN_UID_MAP")
    if mode == "rootful":
        require(rows == [(0, 0, 4294967295)], "unexpected rootful mapping", "UNKNOWN_UID_MAP")
    elif mode == "userns-remap":
        require(len(rows) == 1 and rows[0][0] == 0 and rows[0][1] > 0, "unexpected remap", "UNKNOWN_UID_MAP")
    elif mode == "rootless":
        require(len(rows) == 2 and rows[0][0] == 0 and rows[0][2] == 1 and rows[0][1] > 0
                and rows[1][0] == 1 and rows[1][1] > 0 and not rows[1][1] <= rows[0][1] < sum(rows[1][1:]),
                "unknown rootless mapping", "UNKNOWN_UID_MAP")
    else:
        raise Refusal("UNKNOWN_UID_MAP", "unknown mapping mode")
    for start, base, size in rows:
        if start <= value < start + size:
            return base + value - start
    raise Refusal("UNKNOWN_UID_MAP", "runtime ID outside namespace")


def suffix(readonly, shared, enforcing):
    if readonly:
        return ":ro"
    return (":z" if shared else ":Z") if enforcing else ""


def _path_keys(path):
    norm = os.path.normpath(str(path))
    keys = {norm}
    if norm.startswith("/private/"):
        keys.add(norm[len("/private"):] or "/")
    elif norm.startswith("/"):
        keys.add("/private" + norm)
    return keys


def safe_path(raw):
    path = Path(raw)
    require(path.is_absolute() and ".." not in path.parts and not re.search(r"[:,\r\n]", str(path)), "unsafe bind path")
    if _path_keys(path) & _BLOCKED_EXACT:
        raise Refusal("PLATFORM_PREFLIGHT", "system mount refused")
    anc = path
    while not anc.exists() and anc != anc.parent:
        require(not anc.is_symlink(), "invalid data directory")
        anc = anc.parent
    require(not anc.is_symlink(), "invalid data directory")
    resolved = path.resolve()
    if _path_keys(resolved) & _BLOCKED_EXACT:
        raise Refusal("PLATFORM_PREFLIGHT", "system mount refused")
    for candidate in (path, resolved):
        require(len(candidate.parts) >= 3 and candidate.parts[1] not in
                ("etc", "usr", "sys", "proc", "dev", "bin", "sbin", "boot", "lib", "lib64", "run", "System", "Library"),
                "system mount refused")
        require(not str(candidate).startswith(("/var/run/", "/var/lib/docker", "/private/etc/", "/private/var/run/", "/private/var/lib/docker")),
                "system mount refused")
    require(not path.is_symlink() and (not resolved.exists() or resolved.is_dir()), "invalid data directory")
    return resolved


WRITE_TEST = r'''set -efu
umask 077
cd "$1"
verify_directory() {
    d=$(mktemp -d .dl-write.XXXXXXXX) || exit 21
    trap 'rm -f "$d/a" "$d/b"; rmdir "$d"' EXIT
    : > "$d/a"
    mv "$d/a" "$d/b"
    rm "$d/b"
    rmdir "$d"
    trap - EXIT
}
verify_directory
IFS=/
for part in $2; do
    case "$part" in .|..|'') exit 22;; esac
    [ ! -L "$part" ] || exit 23
    [ -d "$part" ] || mkdir "$part"
    cd "$part"
done
if [ -n "$2" ]; then verify_directory; fi
'''

# Confirm the mounted inode is the one we held, then chown only that empty directory.
REPAIR_SCRIPT = r'''set -efu
token=$(cat /probe/.dl-volume-identity) || exit 31
test "$token" = "$2" || exit 32
rm -f /probe/.dl-volume-identity
contents=$(ls -A /probe)
test -z "$contents" || exit 33
chown "$1" /probe
'''

_IDENTITY_NAME = ".dl-volume-identity"


def pg_relative(service, config, target):
    env = dict(item.split("=", 1) for item in config.get("Env") or [] if "=" in item)
    svc_env = service.get("environment") or {}
    if isinstance(svc_env, list):
        for item in svc_env:
            if isinstance(item, str) and "=" in item:
                key, value = item.split("=", 1)
                env[key] = value
    elif isinstance(svc_env, dict):
        env.update(svc_env)
    pgdata = env.get("PGDATA")
    require(isinstance(pgdata, str) and pgdata.startswith("/"), "missing or relative PGDATA")
    pg = PurePosixPath(pgdata)
    require(".." not in pg.parts and pg.is_relative_to(target), "PGDATA outside data bind")
    return "/".join(pg.relative_to(target).parts)


def _volume_pull_policy(engine, request):
    requested = request.get("pull_policy") if isinstance(request, dict) else None
    if requested in ("always", "missing", "never"):
        return requested
    env = getattr(engine, "env", None) or {}
    if isinstance(env, dict) and env.get("MEGA2_DEPLOY_PULL_POLICY") in ("always", "missing", "never"):
        return env["MEGA2_DEPLOY_PULL_POLICY"]
    if hasattr(engine, "_resolved_pull_policy"):
        return engine._resolved_pull_policy(default="missing")
    return "missing"


def _pull_failure(image, exc):
    text = str(exc)
    if "timed out" in text or "timeout" in text.lower():
        return Refusal("PLATFORM_PREFLIGHT", f"timed out pulling image {image}")
    return Refusal("PLATFORM_PREFLIGHT", f"failed to pull image {image}")


def _ensure_service_image(engine, snap, image, pull_policy, mutate):
    if pull_policy == "always":
        try:
            mutate(["pull", image])
        except Refusal as exc:
            _reraise_stop(exc)
            raise _pull_failure(image, exc) from exc
    try:
        raw = engine.run(engine.check(snap) + ["image", "inspect", image], timeout=5)
        return json.loads(raw)[0]
    except Refusal as exc:
        _reraise_stop(exc)
        if pull_policy == "missing":
            try:
                mutate(["pull", image])
                raw = engine.run(engine.check(snap) + ["image", "inspect", image], timeout=5)
                return json.loads(raw)[0]
            except Refusal as pull_exc:
                _reraise_stop(pull_exc)
                raise _pull_failure(image, pull_exc) from pull_exc
        raise Refusal(
            "PLATFORM_PREFLIGHT",
            f"image {image} is missing locally (pull policy is {pull_policy}); pull it first",
        ) from exc


def inspect_writer(engine, snap, role, service, target, pull_policy, mutate):
    image = service["image"]
    require(image and not image.startswith("-"), "invalid image")
    metadata = _ensure_service_image(engine, snap, image, pull_policy, mutate)
    config = metadata["Config"]
    image_id = metadata.get("Id") or image

    def lookup(user):
        output = mutate(["run", "--rm", "--pull=never", "--network=none", "--read-only",
                         "--user", user, "--entrypoint", "/bin/sh", metadata["Id"],
                         "-ec", "id -u; id -g; id -G"])
        uid, gid, groups = output.splitlines()
        return numeric(uid), numeric(gid), [numeric(group) for group in groups.split()]

    ids = identity(role, service, config, lookup)
    relative = pg_relative(service, config, target) if role == "postgres" else ""
    return ids, relative, image_id


def _ensure_parent_dir(path):
    missing = []
    cur = path.parent
    while not cur.exists():
        require(not cur.is_symlink(), "unsafe bind parent symlink")
        require(cur != cur.parent, "invalid bind parent")
        missing.append(cur)
        cur = cur.parent
    require(not cur.is_symlink() and cur.is_dir(), "invalid bind parent")
    for anc in reversed(missing):
        anc.mkdir(mode=0o755)


def _assert_protected_parent(parent):
    require(not parent.is_symlink() and parent.resolve() == parent, "unprotected symlink parent", "VOLUME_DENIED")
    pstat = parent.lstat()
    require(stat.S_ISDIR(pstat.st_mode), "invalid bind parent", "VOLUME_DENIED")
    if (pstat.st_mode & stat.S_IWOTH) and not (pstat.st_mode & stat.S_ISVTX):
        raise Refusal("VOLUME_DENIED", "refusing exclusive repair under world-writable parent without sticky bit")
    if pstat.st_uid not in (0, os.getuid()):
        raise Refusal("VOLUME_DENIED", "refusing exclusive repair under foreign-owned parent directory")


def _plant_identity(dir_fd, token):
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(_IDENTITY_NAME, flags, 0o600, dir_fd=dir_fd)
    try:
        os.write(fd, token.encode())
    finally:
        os.close(fd)


def _clear_identity(dir_fd, token):
    """Remove only the exclusive token this invocation planted."""
    if not token:
        return
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(_IDENTITY_NAME, flags, dir_fd=dir_fd)
    except OSError:
        return
    try:
        current = os.read(fd, 128).decode("utf-8", "replace")
    finally:
        os.close(fd)
    if current != token:
        return
    try:
        os.unlink(_IDENTITY_NAME, dir_fd=dir_fd)
    except OSError:
        pass


def _missing_prefixes(path, relative):
    missing = []
    cursor = path
    for part in [item for item in str(relative or "").split("/") if item]:
        cursor = cursor / part
        if not cursor.exists():
            missing.append(cursor)
    return missing


def _remove_empty_created(paths):
    for directory in reversed(paths):
        try:
            if directory.is_dir() and not directory.is_symlink() and not any(directory.iterdir()):
                directory.rmdir()
        except OSError:
            pass


def _host_repair_hint(path, uid, gid):
    return f"run: chown {uid}:{gid} {path}"


def _held(dir_fd, path, before):
    return (not path.is_symlink() and path.resolve() == path and path.is_dir()
            and os.path.samestat(before, os.fstat(dir_fd)) and os.path.samestat(before, path.lstat()))


def _listdir_fd(dir_fd: int) -> list[str]:
    """Rewind an open directory descriptor before listing so Linux fdopendir does not stay at EOF."""
    os.lseek(dir_fd, 0, os.SEEK_SET)
    return os.listdir(dir_fd)


def volumes(engine, request, selinux_path=Path("/sys/fs/selinux/enforce"), audit_reader=None):
    require(not engine.dry, "dry-run forbids volume probes", "DRY_RUN_FORBIDDEN")
    binds = [(role, svc, mount) for role, svc in request["services"].items()
             for mount in svc.get("volumes", []) if mount["type"] == "bind"]
    if not binds:
        return []
    snap = Snapshot(**request["engine"])
    engine.check(snap)
    pull_policy = _volume_pull_policy(engine, request)
    require(pull_policy in ("always", "missing", "never"), "invalid pull policy")
    enforcing = _selinux_enforcing(engine, selinux_path)
    sources = [Path(mount["source"]).resolve() for _, _, mount in binds]
    plans, result = [], []
    for (role, service, mount), path in zip(binds, sources):
        target = mount["target"]
        readonly = mount.get("read_only", False)
        require(type(readonly) is bool, "invalid read_only")
        shared = sources.count(path) > 1 or any(path in other.parents or other in path.parents for other in sources)
        if not readonly:
            path = safe_path(mount["source"])
            require(role in TARGETS and (target == TARGETS[role] or
                    (role == "postgres" and target.startswith("/var/lib/postgresql/"))), "unknown writable bind")
        label = suffix(readonly, shared, enforcing)
        row = {"role": role, "target": target, "suffix": label, "mount": f"{path}:{target}{label}"}
        result.append(row)
        if not readonly:
            plans.append((row, path, shared, service))
    if not plans:
        return result
    require(all(not mount.get("read_only") or all(
        src != plan[1] and plan[1] not in src.parents and src not in plan[1].parents
        for plan in plans) for (_, _, mount), src in zip(binds, sources)), "mixed writable and read-only trees")

    def mutate(args):
        timeout = PULL_TIMEOUT if args[:1] == ["pull"] else 10
        if hasattr(engine, "mutate_volume"):
            try:
                return engine.mutate_volume(snap, args, timeout=timeout)
            except TypeError:
                return engine.mutate_volume(snap, args)
        try:
            return engine.mutate(snap, args, timeout=timeout)
        except TypeError:
            return engine.mutate(snap, args)

    image = PROBE_IMAGE
    if hasattr(engine, "_ensure_probe_image"):
        engine._ensure_probe_image(snap, image, pull_policy=pull_policy)
    helper = ["run", "--rm", "--pull=never", "--network=none", "--read-only"]
    maps = mutate(helper + [image, "sh", "-ec", "cat /proc/self/uid_map; echo sep; cat /proc/self/gid_map"])
    uids, gids = maps.split("sep")
    # Validate every identity and both mappings before creating or chowning anything.
    for row, path, shared, service in plans:
        (uid, gid, groups), pg, image_id = inspect_writer(
            engine, snap, row["role"], service, row["target"], pull_policy, mutate)
        row.update(uid=uid, gid=gid, groups=groups, pgdata=pg, image_id=image_id,
                   host_uid=mapped(snap.mode, uids, uid), host_gid=mapped(snap.mode, gids, gid),
                   host_groups=[mapped(snap.mode, gids, group) for group in groups])
    for row, path, shared, service in sorted(
        plans,
        key=lambda item: (0 if item[0]["role"] == "mega2" else 1),
    ):
        co_roles = {
            r
            for (r, _svc, m), p in zip(binds, sources)
            if p == path and not m.get("read_only", False)
        }
        allow_shared_app_data = shared and bool(co_roles) and co_roles <= _MEGA2_DATA_CO_OWNERS and not any(
            path != p and (path in p.parents or p in path.parents)
            for p in sources
        )
        engine.check(snap)
        fresh = False
        if not path.exists():
            require(not shared or allow_shared_app_data, "shared directory must already exist")
            _ensure_parent_dir(path)
            _assert_protected_parent(path.parent)
            try:
                path.mkdir(mode=0o700)
            except FileExistsError as exc:
                raise Refusal("VOLUME_DENIED", "bind appeared during exclusive create") from exc
            fresh = True
        created = _missing_prefixes(path, row.get("pgdata") or "")
        o_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            dir_fd = os.open(path, o_flags)
        except PermissionError:
            o_path = getattr(os, "O_PATH", 0)
            if fresh or not o_path:
                raise
            dir_fd = os.open(path, o_path | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
        token = ""
        probe_ok = False
        before = None
        hint = _host_repair_hint(path, row["host_uid"], row["host_gid"])
        try:
            before = os.fstat(dir_fd)
            require(_held(dir_fd, path, before), "bind changed", "VOLUME_DENIED")
            bind = ["-v", f"{path}:/probe{row['suffix']}"]
            user = f"{row['uid']}:{row['gid']}"
            args = helper + ["--user", user] + [arg for group in row["groups"] for arg in ("--group-add", str(group))]
            # The relative PGDATA is the last argument. Dropping it skips the data directory.
            test = args + bind + [image, "sh", "-ec", WRITE_TEST, "probe", "/probe", row["pgdata"]]
            audit_before = _audit_snapshot(audit_reader)
            try:
                mutate(test)
            except ValueError as exc:
                _reraise_stop(exc)
                if "AppArmor" in str(exc) or "relabel" in str(exc):
                    raise
                mac_reason = confirmed_mac_denial(engine, path, audit_before, audit_reader=audit_reader)
                if mac_reason:
                    raise Refusal("VOLUME_DENIED", f"{row['role']} write probe failed ({mac_reason})") from exc
                if str(exc) != "permission denied" or not fresh or (shared and not allow_shared_app_data):
                    raise Refusal("VOLUME_DENIED", f"{row['role']} write probe failed ({exc}). Check AppArmor and SELinux audit logs. If this directory is empty, delete it and retry, or {hint}") from exc
                if _mac_policy_enabled(engine) and not (audit_before.get("ok") and audit_before.get("text", "").strip()):
                    raise Refusal(
                        "VOLUME_DENIED",
                        f"{row['role']} write probe failed (ambiguous permission denied while AppArmor or SELinux is enabled and no audit log is readable). {hint}",
                    ) from exc
                _assert_protected_parent(path.parent)
                require(_held(dir_fd, path, before), "bind replaced", "VOLUME_DENIED")
                require(not _listdir_fd(dir_fd), f"bind no longer empty. {hint}", "VOLUME_DENIED")
                # Remapped helper root cannot enter a host-owned 0700 leaf. Repair
                # the held inode on the host when the installer is allowed to.
                try:
                    os.fchown(dir_fd, row["host_uid"], row["host_gid"])
                except OSError:
                    require(_held(dir_fd, path, before), "bind replaced", "VOLUME_DENIED")
                    require(not _listdir_fd(dir_fd), f"bind no longer empty. {hint}", "VOLUME_DENIED")
                    token = secrets.token_hex(16)
                    try:
                        _plant_identity(dir_fd, token)
                    except OSError as plant_exc:
                        token = ""
                        raise Refusal(
                            "VOLUME_DENIED",
                            f"{row['role']} ownership repair refused (identity token already present). {hint}",
                        ) from plant_exc
                    require(_held(dir_fd, path, before), "bind replaced", "VOLUME_DENIED")
                    require(_listdir_fd(dir_fd) == [_IDENTITY_NAME], f"bind no longer empty. {hint}", "VOLUME_DENIED")
                    try:
                        # The container checks the token on the mounted inode before chown.
                        mutate(helper + ["--user", "0:0"] + bind + [image, "sh", "-ec", REPAIR_SCRIPT, "repair", user, token])
                    except ValueError as repair_exc:
                        _clear_identity(dir_fd, token)
                        token = ""
                        _reraise_stop(repair_exc)
                        raise Refusal("VOLUME_DENIED", f"{row['role']} ownership repair refused ({repair_exc}). {hint}") from repair_exc
                require(_held(dir_fd, path, before), "bind replaced during ownership repair", "VOLUME_DENIED")
                try:
                    mutate(test)
                except ValueError as retry_exc:
                    _reraise_stop(retry_exc)
                    if "AppArmor" in str(retry_exc) or "relabel" in str(retry_exc):
                        raise
                    mac_retry = confirmed_mac_denial(engine, path, audit_before, audit_reader=audit_reader)
                    detail = mac_retry or str(retry_exc)
                    raise Refusal("VOLUME_DENIED", f"{row['role']} write probe failed after ownership repair ({detail}). Check AppArmor and SELinux audit logs. {hint}") from retry_exc
            probe_ok = True
        finally:
            try:
                _clear_identity(dir_fd, token)
            except OSError:
                pass
            os.close(dir_fd)
            # Only remove directories that still name the inode this probe held.
            # A swapped path must not delete the replacement.
            still_ours = False
            if before is not None:
                try:
                    still_ours = (not path.is_symlink()) and path.is_dir() and os.path.samestat(before, path.lstat())
                except OSError:
                    still_ours = False
            if still_ours:
                _remove_empty_created(created)
                if fresh and not probe_ok:
                    _remove_empty_created([path])
    return result


def dispatch(action, request, dry=False):
    if action == "warnings":
        scope = "local"
        if isinstance(request, dict):
            scope = request.get("access.scope") or request.get("access") or "local"
        return {"warnings": warnings(scope)}
    engine = Engine(dry=dry)
    if action == "snapshot":
        return asdict(engine.preflight())
    if action == "check":
        engine.check(Snapshot(**request))
        return {"verified": True}
    if action == "compose":
        snap = engine.snapshot()
        if engine.dry:
            return {"engine": asdict(snap), "deferred": ["compose", "resources", "containers"]}
        policy = request.get("pull_policy") if isinstance(request, dict) else None
        caps = compose_caps(engine.run, ["docker", "--host", snap.endpoint, "compose"], pull_policy=policy)
        return {"engine": asdict(snap), "compose": caps}
    if action == "resources":
        return resources(engine, request or {})
    if action == "volumes":
        return volumes(engine, request or {})
    raise Refusal("PLATFORM_PREFLIGHT", "unknown platform action")


def cli(args):
    import sys
    try:
        require(len(args) in (1, 2) and (len(args) == 1 or args[1] == "--dry-run"), "invalid probe arguments")
        require(args[0] in ("snapshot", "check", "compose", "resources", "warnings", "volumes"), "unknown platform action")
        if args[0] in ("snapshot", "compose"):
            request = {}
        elif args[0] == "warnings":
            if sys.stdin.isatty():
                request = {}
            else:
                raw = sys.stdin.read()
                request = json.loads(raw) if raw.strip() else {}
        else:
            require(not sys.stdin.isatty(), "expected JSON input on stdin")
            request = json.load(sys.stdin)
        print(json.dumps(dispatch(args[0], request, len(args) == 2), sort_keys=True))
        return 0
    except Refusal as exc:
        print(json.dumps({"error": {"code": exc.code, "message": str(exc)}}), file=sys.stderr)
        return 2
    except (ValueError, TypeError, KeyError, AttributeError, IndexError, OSError, http.client.HTTPException) as exc:
        message = str(exc) if type(exc) is ValueError else "invalid or unavailable probe input"
        print(json.dumps({"error": {"code": "PLATFORM_PREFLIGHT", "message": message}}), file=sys.stderr)
        return 2


PERSISTENT_SYSTEMD_LAYERS = (
    "/etc/systemd/system.control",
    "/etc/systemd/system",
    "/etc/systemd/system.attached",
    "/usr/local/lib/systemd/system",
    "/usr/lib/systemd/system",
    "/lib/systemd/system",
)
RUN_SYSTEMD_LAYERS = (
    "/run/systemd/system",
    "/run/systemd/system.control",
    "/run/systemd/system.attached",
    "/run/systemd/generator",
    "/run/systemd/generator.early",
    "/run/systemd/generator.late",
    "/run/systemd/transient",
)
MOUNT_SECTION_KEYS = ("What", "Where", "Type", "Options")


def dropin_dir_names(unit_name):
    """`D(unit)`: `<unit>.d`, every dashed prefix `<prefix>-.mount.d` and `mount.d`.

    Directories are returned most specific first, so a same-named drop-in in
    `srv-data-.mount.d` is resolved before the one in `srv-.mount.d`.
    """
    base = str(unit_name)
    if base.endswith(".mount"):
        base = base[: -len(".mount")]
    names = ["%s.mount.d" % base]
    parts = base.split("-")
    for index in range(len(parts) - 1, 0, -1):
        names.append("%s-.mount.d" % "-".join(parts[:index]))
    names.append("mount.d")
    unique = []
    for name in names:
        if name not in unique:
            unique.append(name)
    return unique


def parse_mount_dropin(text):
    """The `[Mount]` keys one drop-in defines.

    A trailing backslash continues the value on the next line, matching
    systemd. An unfinished continuation is refused rather than truncated.
    """
    section = None
    values = {}
    pending_key = None
    pending_value = ""
    for raw in str(text).splitlines():
        line = raw.strip()
        if pending_key is not None:
            if line.startswith("#") or line.startswith(";"):
                # A comment line inside a continuation is ignored, exactly as
                # systemd.syntax documents, so it cannot swallow the next value.
                continue
            continued = line.endswith("\\")
            piece = line[:-1].rstrip() if continued else line
            pending_value = (pending_value + " " + piece).strip()
            if continued:
                continue
            values[pending_key] = pending_value
            pending_key = None
            pending_value = ""
            continue
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            continue
        if section != "Mount" or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if value.endswith("\\"):
            pending_key = key
            pending_value = value[:-1].rstrip()
            continue
        values[key] = value
    if pending_key is not None:
        raise ValueError("unterminated Options continuation in mount drop-in")
    return values


def _read_dropin_nofollow(path):
    """Read a regular drop-in without following a symlink swapped in after lstat."""
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags)
    try:
        chunks = []
        while True:
            block = os.read(fd, 65536)
            if not block:
                break
            chunks.append(block)
    finally:
        os.close(fd)
    return b"".join(chunks).decode("utf-8")


def scan_dropin_conflicts(unit_name, *, layers=PERSISTENT_SYSTEMD_LAYERS, extra_roots=RUN_SYSTEMD_LAYERS,
                          reader=None):
    """Every `[Mount]` drop-in across the six persistent layers and `/run/*`.

    Directory entries are `lstat`ed. A symlink is evidence, not a directory to
    follow, and a failed listing is raised instead of treated as absence.
    """
    conflicts = []
    for name in dropin_dir_names(unit_name):
        for layer in tuple(layers) + tuple(extra_roots):
            directory = os.path.join(layer, name)
            try:
                info = os.lstat(directory)
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(info.st_mode):
                conflicts.append({"path": directory, "reason": "symlink", "keys": [], "values": {}})
                continue
            if not stat.S_ISDIR(info.st_mode):
                conflicts.append({"path": directory, "reason": "not_directory", "keys": [], "values": {}})
                continue
            for entry in sorted(os.listdir(directory)):
                if not str(entry).endswith(".conf"):
                    continue
                path = os.path.join(directory, entry)
                file_info = os.lstat(path)
                if stat.S_ISLNK(file_info.st_mode) or not stat.S_ISREG(file_info.st_mode):
                    conflicts.append({"path": path, "reason": "symlink", "keys": [], "values": {}})
                    continue
                text = reader(path) if reader is not None else _read_dropin_nofollow(path)
                values = parse_mount_dropin(text)
                keys = sorted(key for key in values if key in MOUNT_SECTION_KEYS)
                if keys:
                    conflicts.append({
                        "path": path, "reason": "mount_section", "keys": keys, "values": values,
                    })
    return conflicts


# ---------------------------------------------------------------------------
# Darwin fstab / vifs / volume probes (DL-109)
# ---------------------------------------------------------------------------

import plistlib

DARWIN_VIFS_PATH = "/usr/sbin/vifs"
DARWIN_FSTAB_PATH = "/private/etc/fstab"
DARWIN_RESTRICTED_VOLUMES = ("/", "/System/Volumes/Data")


def diskutil_info(host, path):
    """`diskutil info -plist <path>` parsed into a dictionary."""
    rc, out, err = host.run(["/usr/sbin/diskutil", "info", "-plist", path])
    if rc != 0:
        raise ValueError("diskutil info failed for %s: %s" % (path, str(err).strip()))
    payload = out.encode("utf-8") if isinstance(out, str) else out
    try:
        parsed = plistlib.loads(payload)
    except Exception as exc:
        raise ValueError("diskutil plist is unreadable for %s" % path) from exc
    if not isinstance(parsed, dict):
        raise ValueError("diskutil plist for %s is not a dictionary" % path)
    return parsed


def vifs_process_names(ps_output):
    """Basenames reported by `ps -axo comm=`."""
    names = []
    for line in str(ps_output).splitlines():
        text = line.strip()
        if text:
            names.append(os.path.basename(text))
    return names


def vifs_running(host):
    """True only when `ps` or `pgrep` positively sees vifs. Failed probes raise."""
    rc, out, err = host.run(["ps", "-axo", "comm="])
    if rc != 0:
        raise OSError("ps probe failed: %s" % str(err).strip())
    if "vifs" in vifs_process_names(out):
        return True
    rc, out, err = host.run(["pgrep", "-x", "vifs"])
    if rc == 0 and str(out).strip():
        return True
    if rc == 1:
        return False
    raise OSError("pgrep probe failed with status %s" % rc)


# ---------------------------------------------------------------------------
# Persistent systemd mount evaluation (DL-50)
# ---------------------------------------------------------------------------


def persistent_layers_only(layers=None):
    """The six persistent layers with every `/run/systemd/*` path removed."""
    chosen = []
    for layer in (layers if layers is not None else PERSISTENT_SYSTEMD_LAYERS):
        text = str(layer).rstrip("/")
        if text.startswith("/run/systemd"):
            continue
        chosen.append(text)
    return tuple(chosen)


def _dropin_text(path, reader):
    if reader is not None:
        return reader(str(path))
    return _read_dropin_nofollow(path)


def _unit_presence(unit_path):
    """Distinguish absence, a mask/symlink, an empty fragment and a usable file."""
    try:
        info = os.lstat(str(unit_path))
    except FileNotFoundError:
        return {"state": "absent"}
    if stat.S_ISLNK(info.st_mode):
        return {"state": "mask", "path": str(unit_path)}
    if not stat.S_ISREG(info.st_mode):
        return {"state": "unusable", "path": str(unit_path)}
    if info.st_size == 0:
        return {"state": "empty", "path": str(unit_path)}
    return {"state": "present", "path": str(unit_path), "size": info.st_size}


def evaluate_persistent_systemd_mount(mp, unit_name, fstab_entry=None, *, layers=None, extra_roots=None,
                                      reader=None):
    """AC1: merge the six persistent layers into one mount definition.

    A present unit fragment, including an empty mask, blocks `fstab` fallback.
    Symlinked drop-ins and unusable fragments refuse instead of selecting a
    lower-priority file. The selected `What` and `Where` must be usable and
    `Where` must equal the requested mount point.
    """
    persistent = persistent_layers_only(layers)
    selected = None
    selected_path = None
    for layer in persistent:
        unit_path = Path(layer) / str(unit_name)
        presence = _unit_presence(unit_path)
        if presence["state"] == "absent":
            continue
        if presence["state"] in ("mask", "empty", "unusable"):
            raise ValueError("unit %s is masked or unusable at %s" % (unit_name, unit_path))
        parsed = parse_mount_dropin(_dropin_text(unit_path, reader))
        if not parsed or not parsed.get("Where") or not parsed.get("What"):
            raise ValueError("unit %s at %s is not a usable mount fragment" % (unit_name, unit_path))
        selected = parsed
        selected_path = str(unit_path)
        break
    if selected is None:
        if not fstab_entry:
            raise ValueError("no persistent unit or fstab entry for %s" % unit_name)
        selected = dict(fstab_entry)
        if not selected.get("Where") or not selected.get("What"):
            raise ValueError("fstab entry for %s lacks What or Where" % unit_name)
    values = {
        "What": selected.get("What", ""),
        "Where": selected.get("Where", ""),
        "Type": selected.get("Type", ""),
        "Options": selected.get("Options", ""),
    }
    by_name = {}
    for layer in persistent:
        for directory_name in dropin_dir_names(unit_name):
            directory = Path(layer) / directory_name
            try:
                info = os.lstat(str(directory))
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise ValueError("drop-in directory %s is not a real directory" % directory)
            for entry in sorted(os.listdir(str(directory))):
                if not str(entry).endswith(".conf"):
                    continue
                path = directory / entry
                file_info = os.lstat(str(path))
                if stat.S_ISLNK(file_info.st_mode) or not stat.S_ISREG(file_info.st_mode):
                    raise ValueError("drop-in %s is a symlink or mask" % path)
                if path.name not in by_name:
                    by_name[path.name] = str(path)
    matched = []
    for name in sorted(by_name):
        path = by_name[name]
        parsed = parse_mount_dropin(_dropin_text(path, reader))
        for key in ("What", "Where", "Type", "Options"):
            if key in parsed:
                values[key] = parsed[key]
        matched.append(path)
    if values["Where"] != str(mp):
        raise ValueError("persistent Where %r does not match mount %s" % (values["Where"], mp))
    if not values["What"]:
        raise ValueError("persistent What is empty for %s" % unit_name)
    volatile = []
    for root in (extra_roots if extra_roots is not None else RUN_SYSTEMD_LAYERS):
        text = str(root).rstrip("/")
        for directory_name in dropin_dir_names(unit_name):
            directory = Path(text) / directory_name
            if not directory.is_dir():
                continue
            for path in sorted(directory.glob("*.conf")):
                volatile.append(str(path))
    return {
        "unit": str(unit_name),
        "mount_point": str(mp),
        "persistent_what": values["What"],
        "persistent_where": values["Where"],
        "persistent_options": values["Options"],
        "matched_dropins": matched,
        "volatile_dropins": volatile,
        "fragment": selected_path,
        "source": "unit" if selected_path else "fstab",
    }


def parse_dropin_paths(show_output):
    """`systemctl show -p DropInPaths <unit>` output into a list of paths."""
    text = str(show_output or "").strip()
    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) > 1:
        raise ValueError("DropInPaths output has more than one property line")
    if text.startswith("DropInPaths="):
        text = text.split("=", 1)[1]
    elif "DropInPaths=" in text:
        raise ValueError("DropInPaths output is ambiguous")
    paths = []
    i = 0
    n = len(text)
    while i < n:
        while i < n and text[i].isspace():
            i += 1
        if i >= n:
            break
        if text[i] == '"':
            i += 1
            buf = []
            while i < n and text[i] != '"':
                if text[i] == "\\" and i + 1 < n:
                    nxt = text[i + 1]
                    if nxt in ("\\", '"'):
                        buf.append(nxt)
                        i += 2
                        continue
                    if nxt == "t":
                        buf.append("\t")
                        i += 2
                        continue
                    if nxt == "n":
                        buf.append("\n")
                        i += 2
                        continue
                    if nxt == "x" and i + 3 < n:
                        hex_pair = text[i + 2:i + 4]
                        if all(ch in "0123456789abcdefABCDEF" for ch in hex_pair):
                            buf.append(chr(int(hex_pair, 16)))
                            i += 4
                            continue
                buf.append(text[i])
                i += 1
            if i >= n or text[i] != '"':
                raise ValueError("DropInPaths output has an unterminated quote")
            i += 1
            if i < n and not text[i].isspace():
                raise ValueError("DropInPaths output has trailing characters after quote")
            paths.append("".join(buf))
        else:
            start = i
            while i < n and not text[i].isspace():
                i += 1
            paths.append(text[start:i])
    return [part for part in paths if part]


if __name__ == "__main__":
    import sys
    sys.exit(cli(sys.argv[1:]))
