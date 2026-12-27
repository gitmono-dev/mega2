"""Locked .part downloads and a pull planner that does not guess shared layers."""
import fcntl
import importlib
import json
import os
import re
import stat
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
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
                raise OSError("lock path is not a single-link regular file")
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            current = os.lstat(lock_path)
            held = os.fstat(fd)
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
        payload = inspect_payload[0] if inspect_payload else None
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
    for item in payload.get("RepoDigests") or []:
        if not isinstance(item, str) or "@sha256:" not in item:
            continue
        repo, digest = item.split("@", 1)
        if wanted and _repo_name(repo) != wanted:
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
    if isinstance(local_images, (str, bytes)):
        return False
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
    if not isinstance(local_images, (list, tuple, set, frozenset)):
        return False
    return image in local_images


def _normalize_digest(value):
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    if _SHA256_RE.fullmatch(text):
        return text
    return None


def _local_info(local_images, image):
    if isinstance(local_images, dict):
        info = local_images.get(image)
        if info is True:
            return {}
        if isinstance(info, dict):
            return info
        return None
    if isinstance(local_images, (list, tuple, set, frozenset)) and image in local_images:
        return {}
    return None


def _require_local_images(local_images):
    if local_images is None:
        return
    if isinstance(local_images, dict):
        for image, info in local_images.items():
            if not isinstance(image, str) or not image:
                raise ValueError("LOCAL_IMAGES_INVALID")
            if info is True or info is None:
                continue
            if not isinstance(info, dict):
                raise ValueError("LOCAL_IMAGES_INVALID")
        return
    if isinstance(local_images, (list, tuple, set, frozenset)):
        if not all(isinstance(item, str) and item for item in local_images):
            raise ValueError("LOCAL_IMAGES_INVALID")
        return
    raise ValueError("LOCAL_IMAGES_INVALID")


def _require_pin_identity(images, pinned, local_images, platform, items):
    by_image = {item["image"]: item for item in items}
    for image in images:
        item = by_image.get(image)
        if item is None or item["action"] != "omit-pull":
            continue
        pin = (pinned or {}).get(image)
        if not _valid_pin(pin):
            raise ValueError("PIN_IDENTITY_REQUIRED:{0}".format(image))
        info = _local_info(local_images, image)
        if info is None:
            raise ValueError("PIN_IDENTITY_REQUIRED:{0}".format(image))
        if platform and info.get("platform") != platform:
            raise ValueError("PLATFORM_MISMATCH:{0}".format(image))
        local_digest = _normalize_digest(info.get("digest"))
        pin_digest = _normalize_digest(pin.get("digest"))
        if local_digest is None or pin_digest is None:
            raise ValueError("PIN_IDENTITY_REQUIRED:{0}".format(image))
        if local_digest != pin_digest:
            raise ValueError("PIN_IDENTITY_MISMATCH:{0}".format(image))


def _candidate_service_map(path):
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        raise ValueError("CANDIDATE_UNREADABLE")
    services = {}
    in_services = False
    current = None
    in_depends = False
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent == 0:
            in_services = stripped == "services:"
            current = None
            in_depends = False
            continue
        if not in_services:
            continue
        if indent == 2 and stripped.endswith(":") and not stripped.startswith("-"):
            current = stripped[:-1].strip().strip("'\"")
            if not current:
                raise ValueError("CANDIDATE_INVALID")
            services[current] = {"image": None, "depends_on": []}
            in_depends = False
            continue
        if current is None:
            continue
        if indent == 4:
            in_depends = False
            if stripped.startswith("image:"):
                services[current]["image"] = stripped.split(":", 1)[1].strip().strip("'\"")
            elif stripped == "depends_on:" or stripped.startswith("depends_on:"):
                rest = stripped.split(":", 1)[1].strip()
                if rest.startswith("[") and rest.endswith("]"):
                    for item in rest[1:-1].split(","):
                        name = item.strip().strip("'\"")
                        if name:
                            services[current]["depends_on"].append(name)
                elif not rest:
                    in_depends = True
            continue
        if in_depends and indent >= 6:
            if stripped.startswith("-"):
                name = stripped[1:].strip().strip("'\"")
                if name:
                    services[current]["depends_on"].append(name)
            elif ":" in stripped:
                name = stripped.split(":", 1)[0].strip().strip("'\"")
                if name and name not in ("condition", "required", "restart"):
                    services[current]["depends_on"].append(name)
    if not services:
        raise ValueError("CANDIDATE_INVALID")
    return services


def _image_matches_candidate(planned, seen, pin):
    if not isinstance(seen, str) or not seen:
        return False
    if seen == planned:
        return True
    digest = _normalize_digest((pin or {}).get("digest")) if isinstance(pin, dict) else None
    if digest and (seen == digest or seen.endswith("@" + digest)):
        return True
    return False


def _verify_execution_set(*, images, services, pinned, candidate):
    mapping = services or {}
    image_list = list(images)
    if set(mapping) - set(image_list):
        raise ValueError("SERVICE_SET_MISMATCH")
    for image in image_list:
        if not mapping.get(image):
            raise ValueError("SERVICE_REQUIRED:{0}".format(image))
    if len(set(mapping[image] for image in image_list)) != len(image_list):
        raise ValueError("SERVICE_SET_MISMATCH")
    if not candidate:
        return
    candidate_services = _candidate_service_map(candidate)
    verified = {mapping[image]: image for image in image_list}
    if set(candidate_services) != set(verified):
        raise ValueError("CANDIDATE_SERVICE_MISMATCH")
    for service, image in verified.items():
        record = candidate_services[service]
        pin = (pinned or {}).get(image) or {}
        if not _image_matches_candidate(image, record.get("image"), pin):
            raise ValueError("CANDIDATE_IMAGE_MISMATCH:{0}".format(service))
        for dep in record.get("depends_on") or []:
            if dep not in candidate_services:
                raise ValueError("CANDIDATE_DEPENDENCY_MISSING:{0}".format(dep))
            if dep not in verified:
                raise ValueError("CANDIDATE_DEPENDENCY_UNVERIFIED:{0}".format(dep))


def _executed_up_argv(plan, policy, all_matched):
    up = list(plan["up_argv"])
    if "--pull" in up:
        index = up.index("--pull")
        del up[index:index + 2]
    if all_matched or policy == "never":
        up.extend(["--pull", "never"])
    else:
        up.extend(["--pull", "missing"])
    return up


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


def _strip_comment(line):
    quote = None
    out = []
    for ch in line:
        if quote:
            out.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
            out.append(ch)
            continue
        if ch == "#":
            break
        out.append(ch)
    return "".join(out).rstrip()


def _parse_scalar(raw):
    text = raw.strip()
    if text in ("{}",):
        return {}
    if text in ("[]",):
        return []
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        return text[1:-1]
    return text


def _compose_mapping(payload):
    """Parse a strict YAML subset and require a services mapping."""
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        return False
    if not text.strip() or text.lstrip().startswith("<"):
        return False
    root = {}
    stack = [(-1, root)]
    saw_content = False
    for raw in text.splitlines():
        if raw.strip().startswith("#") or not raw.strip():
            continue
        if raw.startswith("\t") or raw[: len(raw) - len(raw.lstrip(" "))].find("\t") >= 0:
            return False
        line = _strip_comment(raw)
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        body = line.strip()
        if body.startswith("-"):
            return False
        if ":" not in body:
            return False
        key, _, rest = body.partition(":")
        key = key.strip()
        if not key or key.startswith("-"):
            return False
        while stack and indent <= stack[-1][0]:
            stack.pop()
        if not stack or not isinstance(stack[-1][1], dict):
            return False
        parent = stack[-1][1]
        if key in parent:
            return False
        saw_content = True
        if rest.strip() == "":
            child = {}
            parent[key] = child
            stack.append((indent, child))
        else:
            parent[key] = _parse_scalar(rest)
    if not saw_content or not isinstance(root.get("services"), dict):
        return False
    return True


def _compose_bytes_ok(payload):
    return _compose_mapping(payload)


def plan_pull(*, images, help_text, policy, local_images, pinned, services=None, platform=None, candidate=None):
    _require_local_images(local_images)
    has_policy = compose_has_policy(help_text)
    services = services or {}
    items = []
    for image in images:
        pin = (pinned or {}).get(image) or {}
        present = _present(local_images, image, platform)
        if _valid_pin(pin) and present:
            items.append({"image": image, "action": "omit-pull", "argv": None, "service": services.get(image)})
            continue
        if policy == "never":
            if present:
                items.append({"image": image, "action": "keep-local", "argv": None, "service": services.get(image)})
                continue
            raise ValueError("LOCAL_IMAGE_MISSING:{0}".format(image))
        if not has_policy and policy == "missing" and present:
            items.append({"image": image, "action": "keep-local", "argv": None, "service": services.get(image)})
            continue
        service = services.get(image)
        if not service:
            raise ValueError("SERVICE_REQUIRED:{0}".format(image))
        argv = ["docker", "compose", "--progress", "plain"]
        if candidate:
            argv.extend(["-f", str(candidate)])
        argv.append("pull")
        if has_policy and policy in ("missing", "always"):
            argv.extend(["--policy", policy])
        argv.append(service)
        items.append({"image": image, "action": "pull", "argv": argv, "service": service})
    up = ["docker", "compose", "up", "-d"]
    if candidate:
        up[2:2] = ["-f", str(candidate)]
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


def execute_pinned_up(*, images, help_text, policy, local_images, pinned, services=None,
                      platform=None, candidate=None, runner, attempts=3):
    """Consume a pull plan for one lifecycle `up`.

    `plan_pull` remains side-effect free. Only this function invokes Compose.
    A pin bypass requires matching local digest evidence. The executed `up`
    always carries `--pull`, so a service `pull_policy: always` cannot reopen
    the registry after a local-only or mixed decision.
    """
    if not callable(runner):
        raise ValueError("RUNNER_REQUIRED")
    _require_local_images(local_images)
    _verify_execution_set(images=images, services=services, pinned=pinned, candidate=candidate)
    plan = plan_pull(
        images=images,
        help_text=help_text,
        policy=policy,
        local_images=local_images,
        pinned=pinned,
        services=services,
        platform=platform,
        candidate=candidate,
    )
    items = plan["items"]
    _require_pin_identity(images, pinned, local_images, platform, items)
    all_matched = bool(items) and all(item["action"] == "omit-pull" for item in items)
    commands = []
    pull_count = 0
    if not all_matched:
        for item in items:
            argv = item["argv"]
            if item["action"] != "pull":
                continue
            if argv is None:
                raise ValueError("PULL_ARGV_REQUIRED:{0}".format(item["image"]))
            if "--platform" in argv:
                raise ValueError("PLATFORM_PULL_UNSUPPORTED:{0}".format(item["image"]))
            pulled = False
            for _attempt in range(max(int(attempts), 0)):
                commands.append(list(argv))
                pull_count += 1
                if runner(list(argv)):
                    pulled = True
                    break
            if not pulled:
                return {
                    "ok": False,
                    "all_matched": False,
                    "commands": commands,
                    "pull_count": pull_count,
                    "up_argv": None,
                    "error": "PULL_FAILED:{0}".format(item["image"]),
                    "container_delete": False,
                }
    up_argv = _executed_up_argv(plan, policy, all_matched)
    if all_matched and up_argv[-2:] != ["--pull", "never"]:
        raise ValueError("PIN_BYPASS_REQUIRED")
    if not all_matched and policy != "never" and up_argv[-2:] != ["--pull", "missing"]:
        raise ValueError("PIN_BYPASS_LEAK")
    if policy == "never" and up_argv[-2:] != ["--pull", "never"]:
        raise ValueError("LOCAL_ONLY_PULL_REQUIRED")
    commands.append(list(up_argv))
    if not runner(list(up_argv)):
        return {
            "ok": False,
            "all_matched": all_matched,
            "commands": commands,
            "pull_count": pull_count,
            "up_argv": up_argv,
            "error": "UP_FAILED",
            "container_delete": False,
        }
    return {
        "ok": True,
        "all_matched": all_matched,
        "commands": commands,
        "pull_count": pull_count,
        "up_argv": up_argv,
        "items": items,
        "container_delete": False,
    }


def _write_all(fd, data):
    view = memoryview(data)
    written = 0
    while written < len(view):
        count = os.write(fd, view[written:])
        if count <= 0:
            raise OSError("short write")
        written += count
    return written


def _restore_original(dest, original):
    if original is None:
        if dest.is_file() or dest.is_symlink():
            dest.unlink()
            return False
        return True
    flags = os.O_CREAT | os.O_TRUNC | os.O_WRONLY | os.O_NOFOLLOW
    fd = os.open(str(dest) + ".restore", flags, 0o600)
    try:
        os.write(fd, original)
        _sync(fd)
    finally:
        os.close(fd)
    os.replace(str(dest) + ".restore", dest)
    return True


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
            _sync_dir(dest.parent)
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
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def _parse_services(raw):
    mapping = {}
    for item in (raw or "").split(","):
        if not item:
            continue
        image, sep, service = item.partition("=")
        if not sep or not image or not service:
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
    try:
        response, total = _open_stream(url)
        try:
            result = download_compose(
                url, dest, _iter_chunks(response), bus=bus, expected_length=expected,
                content_length=total, run_id=bus.run_id,
            )
        finally:
            response.close()
        bus.flush_ui()
        if not result["ok"]:
            bus.emit(phase="compose", event="compose.failed", status="error",
                     message="download rejected", terminal=True)
            bus.flush_ui()
            return 1
        bus.emit(phase="compose", event="compose.ready", status="final",
                 message="download ready", total=result.get("total"), terminal=True)
        bus.flush_ui()
        return 0
    except Exception:
        bus.emit(phase="compose", event="compose.failed", status="error",
                 message="download failed", terminal=True)
        bus.flush_ui()
        return 1
    finally:
        bus.close()


def _cli_local_images(raw):
    if isinstance(raw, list):
        if not all(isinstance(item, str) and item for item in raw):
            raise ValueError("LOCAL_IMAGES_INVALID")
        return set(raw)
    if isinstance(raw, dict):
        _require_local_images(raw)
        return raw
    raise ValueError("LOCAL_IMAGES_INVALID")


def _cli_plan_pull(argv, *, execute=False):
    values, _flags = _parse(
        argv,
        ("--images", "--policy", "--pinned", "--local", "--help-text", "--services", "--platform", "--candidate"),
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
    help_text = ""
    if values.get("--help-text"):
        with open(values["--help-text"], "r", encoding="utf-8") as handle:
            help_text = handle.read()
    try:
        local = _cli_local_images(local_raw)
        if execute:
            import subprocess

            def runner(cmd):
                completed = subprocess.run(cmd, check=False, stdout=sys.stderr)
                return completed.returncode == 0

            plan = execute_pinned_up(
                images=images, help_text=help_text, policy=policy, local_images=local, pinned=pinned,
                services=services, platform=values.get("--platform"), candidate=values.get("--candidate"),
                runner=runner,
            )
        else:
            plan = plan_pull(
                images=images, help_text=help_text, policy=policy, local_images=local, pinned=pinned,
                services=services, platform=values.get("--platform"), candidate=values.get("--candidate"),
            )
    except ValueError as exc:
        code = str(exc).split(":", 1)[0]
        return _cli_error(code, "pull plan refused")
    sys.stdout.write(json.dumps(plan, sort_keys=True) + "\n")
    sys.stdout.flush()
    return 1 if execute and not plan["ok"] else 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help"):
        sys.stderr.write("usage: download_pull.py download|plan-pull|up [options]\n")
        return 2
    command, rest = argv[0], argv[1:]
    try:
        if command == "download":
            return _cli_download(rest)
        if command == "up":
            return _cli_plan_pull(rest, execute=True)
        if command == "plan-pull":
            return _cli_plan_pull(rest)
    except ValueError as exc:
        return _cli_error(str(exc).split(":", 1)[0], "unsupported argument")
    except OSError as exc:
        return _cli_error("DOWNLOAD_FAILED", str(exc.strerror or "io error"))
    return _cli_error("UNKNOWN_SUBCOMMAND", "unknown subcommand: {0}".format(command))



PULL_POLICIES = ("always", "missing", "never")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
ACTIVE_NAMESPACE = "mega2-active"


def _manifest():
    return load("manifest")


def _compose():
    return load("compose_gen")


def split_image_ref(ref):
    """Return ``(repository, tag, digest_hex)`` for an image reference."""
    if not isinstance(ref, str) or not ref.strip():
        raise ValueError("image reference must be a non-empty string")
    text = ref.strip()
    if "@sha256:" in text:
        repo, _, digest = text.partition("@sha256:")
        if not repo or not HEX64_RE.match(digest):
            raise ValueError(f"invalid digest reference: {ref!r}")
        return repo, None, digest
    slash = text.rfind("/")
    colon = text.rfind(":")
    if colon > slash:
        repo, tag = text[:colon], text[colon + 1 :]
        if not repo or not tag:
            raise ValueError(f"invalid image reference: {ref!r}")
        return repo, tag, None
    return text, "latest", None


def repository(ref):
    return split_image_ref(ref)[0]


def digest_reference(ref, digest_hex):
    if not HEX64_RE.match(digest_hex or ""):
        raise ValueError("digest must be 64 lowercase hex characters")
    return f"{repository(ref)}@sha256:{digest_hex}"


def is_digest_reference(ref):
    return "@sha256:" in (ref or "")


def normalize_pull_policy(policy):
    value = policy or "always"
    if value not in PULL_POLICIES:
        raise ValueError(f"invalid pull policy: {value}")
    return value


def effective_pull(requested, *, pinned):
    return _compose().effective_pull_policy(requested, pinned=pinned)


def pull_flag(requested, *, pinned):
    return ["--pull", effective_pull(requested, pinned=pinned)]


def should_downgrade(pinned_images, config_refs):
    """True when every pinned service matches its configured image reference."""
    if not pinned_images:
        return False
    if set(config_refs) != set(pinned_images):
        return False
    for service, entry in pinned_images.items():
        if config_refs[service] != entry.get("image_ref"):
            return False
    return True


def compose_pull_argv(project, files, services, *, platform=None):
    argv = ["compose", "-p", project]
    for path in files:
        argv.extend(["-f", str(path)])
    argv.append("pull")
    if platform:
        argv.extend(["--platform", platform])
    argv.extend(str(service) for service in services)
    return argv


def up_argv(project, files, services, *, op="deploy", pull="always", pinned=False):
    return _compose().compose_up_args(project, files, services, op=op, pull=pull, pinned=pinned)


def digest_first_pull(
    project,
    service,
    image_ref,
    digest_hex,
    *,
    docker,
    authority_root,
    tx_id,
    base_compose=None,
    fsync_parent=None,
    platform=None,
):
    """Pull one service by immutable digest through a private candidate compose.

    The candidate compose file is written as ``0600`` and removed after the
    pull. The resulting image id is tagged only as the project-owned current
    tag; the shared floating reference is never touched.
    """
    manifest_mod = _manifest()
    fsync_parent = fsync_parent or manifest_mod.fsync_dir
    ref = digest_reference(image_ref, digest_hex)
    candidate = Path(authority_root) / f"candidate-compose-{tx_id}.yml"
    text = _compose().render_candidate_compose({service: ref}, platform=platform)
    manifest_mod.write_private_atomic(candidate, text.encode("utf-8"), mode=0o600, fsync_parent=fsync_parent)
    files = []
    if base_compose:
        files.append(str(base_compose))
    files.append(str(candidate))
    argv = compose_pull_argv(project, files, [service], platform=platform)
    try:
        rc, out, err = docker.run(*argv)
        if rc != 0:
            if manifest_mod.is_daemon_error(err):
                raise manifest_mod.AuthorityError("DAEMON_UNREACHABLE", err.strip())
            raise manifest_mod.AuthorityError(
                "PINNED_PULL_FAILED",
                f"digest-first pull failed for {service}: {err.strip() or out.strip()}",
            )
        image = manifest_mod.inspect_image(docker, ref)
        if image is None or not image.get("Id"):
            raise manifest_mod.AuthorityError("PINNED_PULL_FAILED", f"digest image {ref} is missing after pull")
        image_id = str(image["Id"])
        tag = _compose().pinned_reference(project, service)
        rc, out, err = docker.run("image", "tag", image_id, tag)
        if rc != 0:
            raise manifest_mod.AuthorityError(
                "PIN_FAILED", f"cannot tag {service} as {tag}: {err.strip() or out.strip()}"
            )
        result = {
            "service": service,
            "image_ref": image_ref,
            "digest": "sha256:" + digest_hex,
            "digest_ref": ref,
            "image_id": image_id,
            "current_tag": tag,
            "pull_argv": argv,
        }
    except Exception:
        try:
            candidate.unlink()
            fsync_parent(candidate.parent)
        except OSError:
            pass
        raise
    try:
        candidate.unlink()
        fsync_parent(candidate.parent)
    except OSError as exc:
        raise manifest_mod.AuthorityError(
            "CANDIDATE_CLEANUP_FAILED", f"cannot remove candidate compose {candidate}: {exc}"
        )
    return result



class PullError(RuntimeError):
    def __init__(self, code, message=""):
        super().__init__(message or code)
        self.code = code
        self.message = message or code


def _candidate_digest(digest):
    text = str(digest or "")
    if text.startswith("sha256:"):
        text = text[len("sha256:"):]
    if not HEX64_RE.match(text):
        raise PullError("DIGEST_REQUIRED", "candidate pull requires a sha256 digest")
    return text


def candidate_digest_ref(repo, digest):
    if not repo or "@" in str(repo) or ":" in str(repo).split("/")[-1]:
        raise PullError("DIGEST_REQUIRED", "repository must not carry a floating tag")
    return "%s@sha256:%s" % (repo, _candidate_digest(digest))


def candidate_tag(project, service, tx_id):
    if not project or not service or not tx_id:
        raise PullError("CANDIDATE_TAG_FAILED", "candidate tag needs project, service and tx_id")
    tag = "mega2-candidate/%s/%s:%s" % (project, service, tx_id)
    if tag.endswith(":latest") or ":latest" in tag:
        raise PullError("LATEST_TAG_MUTATED", "candidate tag must not be a floating latest tag")
    return tag


def _docker_triple(result, code):
    if not isinstance(result, tuple) or len(result) != 3:
        raise PullError(code, "docker run did not return rc, stdout and stderr")
    return result


def latest_image_map(docker):
    """Structured repository, tag, and full image id map for shared :latest refs."""
    rc, out, err = _docker_triple(
        docker.run(["image", "ls", "--format", "{{.Repository}}\t{{.Tag}}\t{{.ID}}"]),
        "LATEST_TAG_MUTATED",
    )
    if rc != 0:
        raise PullError("LATEST_TAG_MUTATED", err or out or "image ls failed")
    found = {}
    for raw in (out or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        parts = line.split("\t")
        if len(parts) != 3:
            raise PullError("LATEST_TAG_MUTATED", "image ls row is not structured")
        repo, tag, image_id = parts
        if tag == "latest" or tag.endswith(":latest"):
            found[(repo, "latest")] = image_id
    return found


def _inspect_image_id(docker, ref):
    rc, out, err = _docker_triple(docker.run(["image", "inspect", ref]), "CANDIDATE_PULL_FAILED")
    if rc != 0 or not out:
        raise PullError("CANDIDATE_PULL_FAILED", err or "cannot inspect %s" % ref)
    try:
        payload = json.loads(out)
    except json.JSONDecodeError as exc:
        raise PullError("CANDIDATE_PULL_FAILED", "image inspect was not JSON") from exc
    image_id = payload.get("Id") if isinstance(payload, dict) else None
    if not image_id:
        raise PullError("CANDIDATE_PULL_FAILED", "image inspect returned no Id for %s" % ref)
    return str(image_id)


def pull_candidate(docker, *, repo, digest, project, service, tx_id):
    """Pull one service by digest, inspect the local id, and tag only the candidate ref."""
    ref = candidate_digest_ref(repo, digest)
    tag = candidate_tag(project, service, tx_id)
    before = latest_image_map(docker)
    rc, out, err = _docker_triple(docker.run(["pull", ref]), "CANDIDATE_PULL_FAILED")
    if rc != 0:
        raise PullError("CANDIDATE_PULL_FAILED", err or out or "pull failed")
    image_id = _inspect_image_id(docker, ref)
    rc, out, err = _docker_triple(docker.run(["tag", image_id, tag]), "CANDIDATE_TAG_FAILED")
    if rc != 0:
        raise PullError("CANDIDATE_TAG_FAILED", err or out or "tag failed")
    tagged = _inspect_image_id(docker, tag)
    if tagged != image_id:
        raise PullError("CANDIDATE_TAG_FAILED", "candidate tag does not point at the inspected image")
    after = latest_image_map(docker)
    if after != before:
        raise PullError("LATEST_TAG_MUTATED", "candidate pull changed a shared :latest mapping")
    return {
        "ref": ref,
        "tag": tag,
        "image_id": image_id,
        "repo": repo,
        "service": service,
        "latest_mutations": [],
    }


if __name__ == "__main__":
    sys.exit(main())
