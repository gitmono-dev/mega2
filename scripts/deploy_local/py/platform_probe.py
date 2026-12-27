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
import shutil
import socket
import subprocess
import time
import urllib.parse
from dataclasses import asdict, dataclass
from pathlib import Path


class Refusal(ValueError):
    def __init__(self, code, message=""):
        self.code = code
        super().__init__(message or code)


def require(ok, message, code="PLATFORM_PREFLIGHT"):
    if not ok:
        raise Refusal(code, message)


def command(args, timeout=2, data=None, merge_stderr=False):
    env = {k: v for k, v in os.environ.items() if k not in ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_API_VERSION")}
    try:
        result = subprocess.run(args, input=data, text=True, capture_output=True,
                                timeout=timeout, env=env, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Refusal("PLATFORM_PREFLIGHT", "probe unavailable or timed out: " + args[0]) from exc
    if result.returncode:
        detail_raw = (result.stderr or "").strip()
        detail = detail_raw.lower()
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
        end = time.monotonic() + 5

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

    def mutate(self, snap, args, timeout=10):
        return self.run(self.check(snap) + args, timeout=timeout)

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
        if "timed out" in str(exc) or "timeout" in str(exc).lower():
            return False
        return False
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
        current = base / directory.lstrip("/")
        require(current.exists() and current.is_dir(), "unresolved cgroup membership")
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
    if engine.dry:
        return {"engine": asdict(engine.snapshot()), "deferred": ["compose", "resources", "containers"]}
    snap = engine.snapshot()
    policy = request.get("pull_policy") or ("always" if request.get("online") else "never")
    caps = compose_caps(engine.run, ["docker", "--host", snap.endpoint, "compose"], pull_policy=policy)
    limits = host_memory(engine)
    if engine.system == "Darwin":
        status = engine.run(["orbctl", "status"], timeout=2)
        require(re.fullmatch(r"(?:OrbStack is |Status:\s*)?running\.?", status.strip(), re.I), "OrbStack not running")
        # MemTotal alone overstates remaining VM RAM. Read the VM's own procfs.
        vm = engine.run(["orbctl", "run", "cat", "/proc/meminfo"], timeout=2)
        limits.append(1024 * int(re.search(r"MemAvailable:\s+(\d+)", vm)[1]))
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
        "warnings": warnings(request.get("access.scope", "local")),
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
        engine.preflight(expected=snap)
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
    raise Refusal("PLATFORM_PREFLIGHT", "unknown platform action")


def cli(args):
    import sys
    try:
        require(len(args) in (1, 2) and (len(args) == 1 or args[1] == "--dry-run"), "invalid probe arguments")
        require(args[0] in ("snapshot", "check", "compose", "resources", "warnings"), "unknown platform action")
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


if __name__ == "__main__":
    import sys
    sys.exit(cli(sys.argv[1:]))
