"""Local deployment preflight. Docker commands are argv arrays bound to one socket."""
import http.client
import json
import os
import platform
import re
import secrets
import socket
import subprocess
import time
from dataclasses import asdict, dataclass


class Refusal(ValueError):
    def __init__(self, code, message=""):
        self.code = code
        super().__init__(message or code)


def require(ok, message, code="PLATFORM_PREFLIGHT"):
    if not ok:
        raise Refusal(code, message)


def command(args, timeout=2, data=None):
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
    return result.stdout.strip()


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


def dispatch(action, request, dry=False):
    engine = Engine(dry=dry)
    if action == "snapshot":
        return asdict(engine.preflight())
    if action == "check":
        engine.check(Snapshot(**request))
        return {"verified": True}
    raise Refusal("PLATFORM_PREFLIGHT", "unknown platform action")


def cli(args):
    import sys
    try:
        require(len(args) in (1, 2) and (len(args) == 1 or args[1] == "--dry-run"), "invalid probe arguments")
        require(args[0] in ("snapshot", "check"), "unknown platform action")
        if args[0] == "snapshot":
            request = {}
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
