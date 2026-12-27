"""Locked .part downloads and a pull planner that does not guess shared layers."""
import fcntl
import importlib
import json
import os
import re
import stat
import subprocess
import sys
import time
import urllib.parse
import uuid
from pathlib import Path


def load(name):
    if __package__:
        return importlib.import_module("." + name, __package__)
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    if root not in sys.path:
        sys.path.insert(0, root)
    return importlib.import_module("deploy_local.py." + name)


events = load("events")


def _sync(fd):
    os.fsync(fd)
    if hasattr(fcntl, "F_FULLFSYNC"):
        try:
            fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
        except OSError:
            return


def _sync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        _sync(fd)
    finally:
        os.close(fd)


def exclusive(lock_path, fn):
    """Hold one stable lock inode. The lock file is not unlinked."""
    lock_path = Path(lock_path)
    for _attempt in range(8):
        flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW
        fd = os.open(lock_path, flags, 0o600)
        try:
            opened = os.stat(fd)
            if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
                raise OSError("lock path is not a single-link regular file")
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            current = os.lstat(lock_path)
            held = os.stat(fd)
            if current.st_ino != held.st_ino or current.st_dev != held.st_dev:
                continue
            return fn()
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(fd)
    raise OSError("lock inode changed")


_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$", re.IGNORECASE)


def _source_label(url):
    parts = urllib.parse.urlsplit(str(url))
    if not parts.scheme and not parts.netloc:
        return "compose-source"
    host = parts.hostname or ""
    if parts.port:
        host = "{0}:{1}".format(host, parts.port)
    return urllib.parse.urlunsplit((parts.scheme, host, parts.path, "", ""))


def _repo_name(reference):
    text = str(reference).split("@", 1)[0]
    slash = text.rfind("/")
    colon = text.rfind(":")
    if colon > slash:
        text = text[:colon]
    return text


def platform_digest(inspect_payload, *, repository=None, platform=None):
    """Return a repo manifest digest. A bare image Id is not a manifest digest."""
    if isinstance(inspect_payload, list):
        payload = inspect_payload[0] if len(inspect_payload) == 1 else None
    else:
        payload = inspect_payload
    if not isinstance(payload, dict):
        raise ValueError("DIGEST_REQUIRED")
    if platform:
        os_name, _, arch = str(platform).partition("/")
        seen_os = payload.get("Os")
        seen_arch = payload.get("Architecture")
        if not seen_os or not seen_arch or seen_os != os_name or seen_arch != arch:
            raise ValueError("PLATFORM_MISMATCH")
    wanted = _repo_name(repository) if repository else None
    found = []
    entries = payload.get("RepoDigests")
    if not isinstance(entries, list):
        raise ValueError("DIGEST_REQUIRED")
    for item in entries:
        if not isinstance(item, str) or "@sha256:" not in item:
            continue
        repo, digest = item.split("@", 1)
        if wanted and repo != wanted:
            continue
        if _SHA256_RE.fullmatch(digest):
            found.append(digest.lower())
    unique = []
    for digest in found:
        if digest not in unique:
            unique.append(digest)
    if len(unique) != 1:
        raise ValueError("DIGEST_REQUIRED")
    return unique[0]


def attribute_layer(line, images):
    tokens = set(re.findall(r"\S+", line or ""))
    hits = [image for image in images if image and image in tokens]
    if len(hits) == 1:
        return hits[0]
    return "unknown"


def compose_has_policy(help_text):
    return bool(re.search(r"(?:^|\s)--policy(?:\s|=|,|$)", help_text or ""))


def _valid_pin(pin):
    if not isinstance(pin, dict):
        return False
    digest = pin.get("digest")
    if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
        return False
    return pin.get("drift") is False


def _present(local_images, image, platform):
    if isinstance(local_images, dict):
        info = local_images.get(image)
        if info is True:
            info = {}
        if not isinstance(info, dict):
            return False
        if platform:
            return info.get("platform") == platform
        return True
    if platform:
        return False
    return image in (local_images or ())


def _length_value(value, label):
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(label)
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    raise ValueError(label)


# Parse syntax trees only. Never construct YAML objects, expand aliases or
# interpolate environment variables from an untrusted template.
_PSYCH_PARSE = r"""
require 'psych'
require 'json'
def plain(node)
  case node
  when Psych::Nodes::Scalar then node.value
  when Psych::Nodes::Sequence then node.children.map { |n| plain(n) }
  when Psych::Nodes::Mapping
    result = {}
    node.children.each_slice(2) do |key, value|
      raise unless key.scalar? && !result.key?(key.value)
      result[key.value] = plain(value)
    end
    result
  else raise
  end
end
docs = Psych.parse_stream(STDIN.read).children
raise unless docs.size == 1
puts JSON.generate(plain(docs.first.root))
"""


def _yaml_document(text):
    try:
        import yaml
    except ImportError:
        try:
            parsed = subprocess.run(
                ["ruby", "--disable-gems", "-EUTF-8", "-e", _PSYCH_PARSE],
                input=text.encode(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=15, check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise ValueError("YAML_PARSER_UNAVAILABLE") from None
        if parsed.returncode:
            raise ValueError("INVALID_COMPOSE")
        return json.loads(parsed.stdout)

    class TemplateLoader(yaml.BaseLoader):
        def compose_node(self, parent, index):
            if self.check_event(yaml.AliasEvent):
                raise ValueError("INVALID_COMPOSE")
            return super().compose_node(parent, index)

        def construct_mapping(self, node, deep=False):
            result = super().construct_mapping(node, deep)
            if len(result) != len(node.value):
                raise ValueError("INVALID_COMPOSE")
            return result

    try:
        return yaml.load(text, Loader=TemplateLoader)
    except yaml.YAMLError:
        raise ValueError("INVALID_COMPOSE") from None


def _compose_mapping(payload):
    document = _yaml_document(payload.decode("utf-8"))
    services = document.get("services") if isinstance(document, dict) else None
    if not isinstance(services, dict) or any(
        not name or not isinstance(service, dict) for name, service in services.items()
    ):
        raise ValueError("INVALID_COMPOSE")
    return services


def _compose_bytes_ok(payload):
    try:
        _compose_mapping(payload)
    except (ValueError, RecursionError):
        return False
    return True


def _validate_local(local):
    if not isinstance(local, (dict, list, set, tuple, frozenset)):
        raise ValueError("INVALID_LOCAL")
    for image in local:
        if not isinstance(image, str) or not image.strip():
            raise ValueError("INVALID_LOCAL")
        if isinstance(local, dict):
            info = local[image]
            if isinstance(info, bool):
                continue
            if not isinstance(info, dict) or ("platform" in info and not (
                isinstance(info["platform"], str) and info["platform"].strip()
            )):
                raise ValueError("INVALID_LOCAL")


def _pull_action(image, policy, has_policy, local_images, platform, pin):
    present = _present(local_images, image, platform)
    if _valid_pin(pin) and present:
        return "omit-pull"
    if policy == "never":
        if not present:
            raise ValueError("LOCAL_IMAGE_MISSING:" + image)
        return "keep-local"
    if not has_policy and policy == "missing" and present:
        return "keep-local"
    return "pull"


def plan_pull(*, images, help_text, policy, local_images, pinned, services=None,
              platform=None, candidate=None, inspect=None):
    """Emit pull commands only for services bound to verified manifest digests."""
    _validate_local(local_images)
    if not isinstance(pinned, dict) or any(not isinstance(v, dict) for v in pinned.values()):
        raise ValueError("INVALID_PINNED")
    if inspect is None:
        inspect = {}
    if not isinstance(inspect, dict):
        raise ValueError("INVALID_INSPECT")
    if policy not in ("always", "missing", "never"):
        raise ValueError("INVALID_ARGUMENT")
    has_policy = compose_has_policy(help_text)
    services = services or {}
    items = []
    bindings = {}
    for image in images:
        pin = pinned.get(image, {})
        action = _pull_action(image, policy, has_policy, local_images, platform, pin)
        service = services.get(image)
        item = {"image": image, "action": action, "argv": None, "service": service}
        items.append(item)
        if action != "pull" and not candidate:
            continue
        if not service or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", service):
            raise ValueError("SERVICE_REQUIRED")
        if service in bindings:
            raise ValueError("DUPLICATE_SERVICE")
        if action == "pull":
            if not platform or not re.fullmatch(r"[a-z0-9]+/[a-z0-9_]+", platform):
                raise ValueError("PLATFORM_REQUIRED")
            digest = platform_digest(inspect.get(image), repository=image, platform=platform)
        elif action == "omit-pull":
            digest = pin["digest"]
        else:
            digest = None
        reference = image
        if digest:
            reference = _repo_name(image) + "@" + digest
            if "@" in image and image.partition("@")[2] != digest:
                raise ValueError("DIGEST_MISMATCH")
            item["digest"] = digest
        item["reference"] = reference
        bindings[service] = reference

    if bindings:
        if not candidate:
            raise ValueError("CANDIDATE_REQUIRED")
        try:
            definitions = _compose_mapping(Path(candidate).read_bytes())
        except (OSError, ValueError, RecursionError):
            raise ValueError("INVALID_CANDIDATE") from None
        for service, reference in bindings.items():
            spec = definitions.get(service, {})
            if spec.get("image") != reference or (platform and spec.get("platform", platform) != platform):
                raise ValueError("CANDIDATE_MISMATCH")

    compose = ["docker", "compose"]
    selection = ["-f", str(candidate)] if candidate else []
    for item in items:
        if item["action"] == "pull":
            argv = compose + ["--progress", "plain"] + selection + ["pull"]
            if has_policy:
                argv.extend(["--policy", policy])
            item["argv"] = argv + [item["service"]]
    up = compose + selection + ["up", "-d"]
    if items and all(item["action"] == "omit-pull" for item in items):
        up.extend(["--pull", "never"])
    return {"has_policy": has_policy, "items": items, "up_argv": up}


def pull_image(service, runner, attempts=3, argv=None):
    commands = []
    planned = list(argv) if argv else ["docker", "compose", "--progress", "plain", "pull", service]
    for _attempt in range(max(int(attempts), 0)):
        commands.append(list(planned))
        if runner(list(planned)):
            return {"ok": True, "commands": commands, "container_delete": False}
    return {"ok": False, "commands": commands, "container_delete": False}


def _write_all(fd, data):
    view = memoryview(data)
    written = 0
    while written < len(view):
        count = os.write(fd, view[written:])
        if count <= 0:
            raise OSError("short write")
        written += count
    return written


def download_compose(url, dest, chunks, *, bus, expected_length=None, content_length=None,
                     render=None, run_id="run", clock=None, hold=0, trace=None):
    dest = Path(dest)
    if dest.is_symlink():
        raise OSError("refusing symlink destination")
    parent_existed = dest.parent.exists()
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not parent_existed:
        os.chmod(dest.parent, 0o700)
    lock_path = dest.with_name(dest.name + ".lock")
    part = dest.with_name("{0}.{1}.{2}.part".format(dest.name, run_id, uuid.uuid4().hex))
    clock = clock or time.monotonic
    label = _source_label(url)

    def body():
        if trace:
            trace("start")
        if hold:
            time.sleep(hold)
        before = None
        if dest.exists() and not dest.is_symlink():
            st = dest.stat()
            before = (st.st_ino, stat.S_IMODE(st.st_mode), dest.read_bytes())
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW
        fd = os.open(part, flags, 0o600)
        written = 0
        try:
            try:
                expected = _length_value(expected_length, "EXPECTED_LENGTH")
                content = _length_value(content_length, "CONTENT_LENGTH")
            except ValueError:
                os.close(fd)
                fd = None
                if part.exists():
                    part.unlink()
                if trace:
                    trace("end")
                return {"ok": False, "reason": "length", "dest_unchanged": True, "bytes": 0}
            total = content
            started = clock()
            previous = started
            try:
                for chunk in chunks:
                    if not isinstance(chunk, (bytes, bytearray)):
                        raise TypeError("download chunk must be bytes")
                    written += _write_all(fd, chunk)
                    now = clock()
                    delta = now - previous
                    if delta > 0:
                        rate = len(chunk) / delta
                    elif now > started:
                        rate = written / (now - started)
                    else:
                        rate = 0
                    if not isinstance(rate, (int, float)) or isinstance(rate, bool):
                        raise TypeError("bytes_per_sec must be numeric")
                    previous = now
                    bus.emit(
                        phase="compose",
                        event="compose.progress",
                        status="running",
                        message="downloading {0}".format(label),
                        total=total,
                        kind="compose.progress",
                        coalesce=True,
                        bytes_per_sec=rate,
                        current=written,
                    )
                _sync(fd)
            except Exception:
                if fd is not None:
                    os.close(fd)
                    fd = None
                if part.exists():
                    part.unlink()
                raise
            os.close(fd)
            fd = None
            limits = [item for item in (expected, content) if item is not None]
            mismatch = any(written != item for item in limits)
            payload = part.read_bytes() if part.exists() else b""
            rendered_ok = True if render is None else bool(render(payload))
            invalid = mismatch or written == 0 or not rendered_ok or not _compose_bytes_ok(payload)
            if invalid:
                if part.exists():
                    part.unlink()
                unchanged = True
                if before is None:
                    unchanged = not dest.exists()
                else:
                    st = dest.stat()
                    unchanged = (
                        st.st_ino == before[0]
                        and stat.S_IMODE(st.st_mode) == before[1]
                        and dest.read_bytes() == before[2]
                    )
                reason = "length" if mismatch or written == 0 else "render"
                if trace:
                    trace("end")
                return {"ok": False, "reason": reason, "dest_unchanged": unchanged, "bytes": written}
            os.replace(part, dest)
            try:
                _sync_dir(dest.parent)
            except OSError:
                return {"ok": False, "reason": "durability", "published": True,
                        "dest_unchanged": False, "bytes": written, "dest": str(dest)}
            if trace:
                trace("end")
            return {"ok": True, "bytes": written, "total": total, "dest": str(dest)}
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if part.exists():
                try:
                    part.unlink()
                except OSError:
                    pass

    return exclusive(lock_path, body)


def _open_stream(url, timeout=30):
    import urllib.request

    scheme = (urllib.parse.urlsplit(url).scheme or "").lower()
    if scheme not in ("http", "https", "file"):
        raise ValueError("UNSUPPORTED_URL_SCHEME")
    request = urllib.request.Request(url, headers={"User-Agent": "deploy-local"})
    response = urllib.request.urlopen(request, timeout=timeout)
    headers = getattr(response, "headers", None)
    pairs = dict(headers.items()) if headers is not None else {}
    return response, events.total_from_headers(pairs)


def _iter_chunks(response, size=65536):
    while True:
        chunk = response.read(size)
        if not chunk:
            break
        yield chunk


def _cli_error(code, message):
    sys.stderr.write(json.dumps({"error": {"code": code, "message": message}}) + "\n")
    sys.stderr.flush()
    return 2


def _parse(argv, value_options, flag_options):
    values = {}
    flags = set()
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg in flag_options:
            flags.add(arg)
        elif arg.startswith("--") and "=" in arg:
            name, _, value = arg.partition("=")
            if name not in value_options:
                raise ValueError("UNKNOWN_ARGUMENT:{0}".format(name))
            values[name] = value
        elif arg in value_options:
            if index + 1 >= len(argv):
                raise ValueError("UNKNOWN_ARGUMENT:{0}".format(arg))
            values[arg] = argv[index + 1]
            index += 1
        else:
            raise ValueError("UNKNOWN_ARGUMENT:{0}".format(arg))
        index += 1
    return values, flags


def _load_json(path):
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("INVALID_JSON")
        return result

    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle, object_pairs_hook=unique)
    except (ValueError, OSError, RecursionError):
        raise ValueError("INVALID_JSON") from None


def _parse_services(raw):
    mapping = {}
    for item in (raw or "").split(","):
        if not item:
            continue
        image, sep, service = item.partition("=")
        if not sep or not image or not service or image in mapping:
            raise ValueError("SERVICE_REQUIRED")
        mapping[image] = service
    return mapping


def _cli_download(argv):
    values, flags = _parse(argv, ("--url", "--dest", "--expected-length", "--log-dir"), ("--events",))
    url = values.get("--url")
    dest = values.get("--dest")
    if not url or not dest:
        return _cli_error("MISSING_ARGUMENT", "download needs --url and --dest")
    expected = values.get("--expected-length")
    if expected is not None:
        try:
            expected = int(expected)
        except ValueError:
            return _cli_error("INVALID_ARGUMENT", "--expected-length must be an integer")
    bus = events.EventBus(
        events="--events" in flags,
        persist=bool(values.get("--log-dir")),
        log_dir=values.get("--log-dir"),
        columns=events.detect_columns(os.environ, sys.stderr),
        no_color=bool(os.environ.get("NO_COLOR")),
        term=os.environ.get("TERM", "xterm"),
        tty=sys.stderr.isatty(),
    )
    result = None
    try:
        try:
            response, total = _open_stream(url)
            try:
                result = download_compose(
                    url, dest, _iter_chunks(response), bus=bus, expected_length=expected,
                    content_length=total, run_id=bus.run_id,
                )
            finally:
                response.close()
        except Exception:
            if result is None:
                result = {"ok": False, "reason": "transfer"}
        bus.flush_ui()
        if result.get("published"):
            bus.emit(phase="compose", event="compose.durability_uncertain", status="error",
                     message="download published but directory sync failed", terminal=True)
        elif not result["ok"]:
            message = "download failed" if result["reason"] == "transfer" else "download rejected"
            bus.emit(phase="compose", event="compose.failed", status="error",
                     message=message, terminal=True)
        else:
            bus.emit(phase="compose", event="compose.ready", status="final",
                     message="download ready", total=result.get("total"), terminal=True)
        bus.flush_ui()
        return 0 if result["ok"] else 1
    finally:
        bus.close()


def _cli_plan_pull(argv):
    values, _flags = _parse(
        argv,
        ("--images", "--policy", "--pinned", "--local", "--help-text", "--services", "--platform", "--candidate", "--inspect"),
        (),
    )
    images = [item for item in (values.get("--images") or "").split(",") if item]
    if not images:
        return _cli_error("MISSING_ARGUMENT", "plan-pull needs --images")
    policy = values.get("--policy") or "always"
    if policy not in ("always", "missing", "never"):
        return _cli_error("INVALID_ARGUMENT", "--policy must be always, missing or never")
    try:
        services = _parse_services(values.get("--services"))
    except ValueError:
        return _cli_error("INVALID_ARGUMENT", "--services must be image=service pairs")
    pinned = _load_json(values["--pinned"]) if values.get("--pinned") else {}
    local_raw = _load_json(values["--local"]) if values.get("--local") else []
    evidence = _load_json(values["--inspect"]) if "--inspect" in values else {}
    if not isinstance(evidence, dict):
        raise ValueError("INVALID_INSPECT")
    help_text = ""
    if values.get("--help-text"):
        with open(values["--help-text"], "r", encoding="utf-8") as handle:
            help_text = handle.read()
    try:
        plan = plan_pull(
            images=images, help_text=help_text, policy=policy, local_images=local_raw, pinned=pinned, inspect=evidence,
            services=services, platform=values.get("--platform"), candidate=values.get("--candidate"),
        )
    except ValueError as exc:
        code = str(exc).split(":", 1)[0]
        return _cli_error(code, "pull plan refused")
    sys.stdout.write(json.dumps(plan, sort_keys=True) + "\n")
    sys.stdout.flush()
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help"):
        sys.stderr.write("usage: download_pull.py download|plan-pull [options]\n")
        return 2
    command, rest = argv[0], argv[1:]
    try:
        if command == "download":
            return _cli_download(rest)
        if command == "plan-pull":
            return _cli_plan_pull(rest)
    except ValueError as exc:
        code = str(exc).partition(":")[0]
        return _cli_error(code if re.fullmatch("[A-Z_]+", code) else "INVALID_ARGUMENT", "unsupported argument")
    except OSError as exc:
        return _cli_error("DOWNLOAD_FAILED", str(exc.strerror or "io error"))
    return _cli_error("UNKNOWN_SUBCOMMAND", "unknown subcommand: {0}".format(command))


if __name__ == "__main__":
    sys.exit(main())
