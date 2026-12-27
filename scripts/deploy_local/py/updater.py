"""Read-only `update --check` for deploy-local.

`cli` is the only gate. `update --check` opens at DL-32. A non-check `update`
stays closed until DL-77.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import subprocess
import sys
from pathlib import Path

sys.dont_write_bytecode = True
_SCRIPTS = str(Path(__file__).resolve().parents[2])
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

UPDATE_CHECK_OPEN = True
UPDATE_CLI_OPEN = False

_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
_VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
_PROJECT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
_KEY_RE = re.compile(
    r"""^(?P<indent>[ \t]*)(?P<key>"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|[A-Za-z0-9_.-]+)\s*:\s*(?P<rest>.*)$"""
)
_PUBLIC_REGISTRIES = frozenset({
    "docker.io",
    "index.docker.io",
    "registry-1.docker.io",
    "ghcr.io",
    "quay.io",
    "gcr.io",
    "public.ecr.aws",
})
_CHECK_FLAGS = ("--check", "--dry-run")
_PRIVATE_REASON = "a private registry has no public release channel, so dual-repo pairing is not applicable"
_STORAGE_REASON = "storage-only publishes one repository, so dual-repo pairing is not applicable"
_UNAVAILABLE_REMOTE = "remote digest evidence is unavailable"
_UNAVAILABLE_LOCAL = "local RepoDigest evidence is unavailable"
_UNAVAILABLE_LEVEL = (
    "the recorded container platform is unavailable, so the digest comparison level cannot be established"
)
_MEGAUI_SERVICE_NAMES = frozenset({
    "megaui",
    "megaui-next",
    "megaui-collab",
    "website",
    "website-db-init",
})
_MEGAUI_REPOSITORIES = frozenset({"megaui", "megaui-next", "megaui-collab", "website"})
_OVERRIDE_NAMES = (
    "pinned-images-override.yml",
    "compose.override.yml",
    "deploy-local.compose.yml",
)
_READ_LIMIT = 1024 * 1024

_WRITE_AUDIT = []
_AUDIT_ROOTS = []
_AUDIT_INSTALLED = False


class UpdateError(RuntimeError):
    def __init__(self, code, message=""):
        super().__init__(message or code)
        self.code = code
        self.message = message or code


def refuse(code, message=None):
    text = message or code
    print(json.dumps({"error": {"code": code, "message": text}}), file=sys.stderr)
    return 2


def parse_update_args(argv):
    """Shared strict parser for the shell adapter and the bundled front door."""
    args = [item for item in argv if item != "--non-interactive"]
    if args and args[0] == "update":
        args = args[1:]
    seen = {}
    for token in args:
        if token not in _CHECK_FLAGS:
            raise UpdateError("UNKNOWN_ARGUMENT", "The argument is not registered.")
        if token in seen:
            raise UpdateError("UNKNOWN_ARGUMENT", "Duplicate option is not accepted.")
        seen[token] = True
    return seen


def cli(argv):
    try:
        seen = parse_update_args(argv)
    except UpdateError as exc:
        return refuse(exc.code, exc.message)
    if "--check" not in seen:
        if not UPDATE_CLI_OPEN:
            return refuse("UPDATE_NOT_YET_ENABLED")
        if "--dry-run" in seen:
            print("UPDATE_DRY_RUN_PREFLIGHT")
            return 0
        return refuse("UPDATE_PLAN_REQUIRED")
    if not UPDATE_CHECK_OPEN:
        return refuse("UPDATE_CHECK_NOT_YET_ENABLED")
    try:
        report = run_deployment_check()
    except UpdateError as exc:
        return refuse(exc.code, exc.message)
    except Exception:
        return refuse("UPDATE_CHECK_EVIDENCE", "update check evidence could not be read")
    sys.stdout.write(render_report(report))
    return 0


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:]
    return cli(list(argv))


def render_report(report):
    """Text report. The marker is line 1 so empty-home dry-runs stay recognizable."""
    lines = [
        "UPDATE_CHECK_READONLY",
        "update_available=%s" % _flag(report.get("update_available")),
        "compose_drift=%s" % _flag(report.get("compose_drift")),
        "compose_status=%s" % (report.get("compose_status") or "unavailable"),
    ]
    for row in report.get("services") or []:
        lines.append(
            "service name=%s local=%s remote=%s changed=%s status=%s docker=%s reason=%s"
            % (
                row.get("name"),
                row.get("local"),
                row.get("remote"),
                _flag(row.get("changed")),
                row.get("status") or "unavailable",
                row.get("docker_status") or "not_requested",
                row.get("reason") or "",
            )
        )
    conflicts = report.get("override_conflicts") or []
    lines.append("override_conflicts=%s" % ",".join(conflicts))
    pairing = report.get("pairing") or {}
    lines.append(
        "pairing status=%s reason=%s"
        % (pairing.get("status") or "unavailable", pairing.get("reason") or "")
    )
    for pair in pairing.get("pairs") or []:
        lines.append("pairing_pair mega2=%s megaui=%s" % (pair.get("mega2"), pair.get("megaui")))
    changed = report.get("concurrent_change") or []
    if changed:
        lines.append("concurrent_change=%s" % ",".join(changed))
    if report.get("evidence_reason"):
        lines.append("evidence=%s" % report["evidence_reason"])
    lines.append(json.dumps(report, sort_keys=True, default=str))
    return "\n".join(lines) + "\n"


def _flag(value):
    if value is True:
        return "true"
    if value is False:
        return "false"
    return "unavailable"


def _normalize_digest(value):
    if not isinstance(value, str):
        return None
    text = value.strip()
    if "@sha256:" in text:
        text = "sha256:" + text.split("@sha256:", 1)[1]
    elif re.fullmatch(r"[0-9a-f]{64}", text):
        text = "sha256:" + text
    if _DIGEST_RE.fullmatch(text):
        return text
    return None


def _service_records(spec):
    """Prefer authoritative pinned_images. An incidental services list cannot shadow them."""
    if not isinstance(spec, dict):
        return []
    pinned = spec.get("pinned_images")
    if isinstance(pinned, dict) and pinned:
        from deploy_local.py.manifest import services_from_pinned_images

        return services_from_pinned_images(pinned)
    services = spec.get("services")
    if not services:
        return []
    rows = []
    for svc in services:
        if not isinstance(svc, dict):
            continue
        ref = svc.get("tag") or svc.get("image_ref") or svc.get("image")
        digest = _normalize_digest(svc.get("repo_digest") or svc.get("digest"))
        if digest is None and isinstance(svc.get("repo_digest"), str):
            digest = _normalize_digest(svc.get("repo_digest"))
        if digest is None:
            for item in svc.get("repo_digests") or []:
                digest = _normalize_digest(item)
                if digest:
                    break
        rows.append({
            "name": svc.get("name"),
            "tag": ref if isinstance(ref, str) else None,
            "repo_digest": digest,
            "image_id": svc.get("image_id"),
            "platform": svc.get("platform") or spec.get("platform"),
        })
    return rows


def _strip_yaml_comment(line):
    """Drop a trailing YAML comment.

    `#` only starts a comment at the start of a line or after whitespace, so a
    plain scalar such as `http://x#y` keeps its `#`.
    """
    out = []
    quote = None
    index = 0
    while index < len(line):
        char = line[index]
        if quote:
            out.append(char)
            if char == quote and (index == 0 or line[index - 1] != "\\"):
                quote = None
            index += 1
            continue
        if char in ("'", '"'):
            quote = char
            out.append(char)
            index += 1
            continue
        if char == "#" and (index == 0 or line[index - 1] in " \t"):
            break
        out.append(char)
        index += 1
    return "".join(out).rstrip()


def _indent_width(text):
    width = 0
    for char in text:
        if char == " ":
            width += 1
        elif char == "\t":
            width += 4
        else:
            break
    return width


def _unquote_key(key):
    if len(key) >= 2 and key[0] == key[-1] and key[0] in ("'", '"'):
        return key[1:-1]
    return key


def _mask_quotes(text):
    masked = []
    quote = None
    for index, char in enumerate(text or ""):
        if quote:
            if char == quote and (index == 0 or text[index - 1] != "\\"):
                quote = None
            masked.append(" ")
            continue
        if char in ("'", '"'):
            quote = char
            masked.append(" ")
            continue
        masked.append(char)
    return "".join(masked)


def _has_override_tag(rest):
    """True when !override is a YAML tag, including after an anchor."""
    masked = _mask_quotes(rest or "").strip()
    if not masked:
        return False
    if masked.startswith("&"):
        parts = masked.split(None, 1)
        masked = parts[1].strip() if len(parts) == 2 else ""
    if masked == "!override" or masked.startswith(("!override ", "!override\t", "!override{", "!override[")):
        return True
    # Flow mappings keep the tag after the key: {ports: !override []}
    # A plain scalar such as `echo !override` is not a tag.
    if "{" not in masked and "[" not in masked:
        return False
    return re.search(r"(?:^|[:\[{,])\s*!override(?:$|[\s\]\},])", masked) is not None


def _split_flow(text):
    """Split a flow collection body on its top-level commas."""
    parts = []
    depth = 0
    quote = None
    current = []
    for index, char in enumerate(text or ""):
        if quote:
            current.append(char)
            if char == quote and (index == 0 or text[index - 1] != "\\"):
                quote = None
            continue
        if char in ("'", '"'):
            quote = char
            current.append(char)
            continue
        if char in "{[":
            depth += 1
        elif char in "}]":
            depth -= 1
        if char == "," and depth == 0:
            parts.append("".join(current))
            current = []
            continue
        current.append(char)
    tail = "".join(current)
    if tail.strip():
        parts.append(tail)
    return parts


def _split_flow_entry(chunk):
    """Split one flow entry into (key, value) at its first top-level colon."""
    depth = 0
    quote = None
    for index, char in enumerate(chunk or ""):
        if quote:
            if char == quote and (index == 0 or chunk[index - 1] != "\\"):
                quote = None
            continue
        if char in ("'", '"'):
            quote = char
            continue
        if char in "{[":
            depth += 1
            continue
        if char in "}]":
            depth -= 1
            continue
        if char == ":" and depth == 0:
            return chunk[:index], chunk[index + 1:]
    return None, chunk


def _flow_services(rest):
    """Service keys of a flow `services: {api: {ports: !override []}}` mapping."""
    text = (rest or "").strip()
    if not text.startswith("{"):
        return []
    body = text[1:-1] if text.endswith("}") else text[1:]
    found = []
    for chunk in _split_flow(body):
        key, value = _split_flow_entry(chunk)
        if key is None:
            continue
        name = _unquote_key(key.strip())
        if not name:
            continue
        if _has_override_tag(value) and name not in found:
            found.append(name)
    return found


def services_with_override(text):
    """Service keys whose mapping carries a real `!override` tag.

    Comments, quoted scalars, block-scalar text and prose do not count.
    """
    in_services = False
    services_indent = 0
    service_indent = None
    current = None
    found = []
    block_indent = None
    pending_tag = False
    for raw in (text or "").splitlines():
        if block_indent is not None:
            # A blank line does not end a block scalar; only a line at or
            # below the block key indent does.
            if not raw.strip():
                continue
            if _indent_width(raw) > block_indent:
                continue
            block_indent = None
        line = _strip_yaml_comment(raw)
        if not line.strip():
            continue
        if pending_tag and current and _has_override_tag(line.strip()):
            if current not in found:
                found.append(current)
            pending_tag = False
            continue
        pending_tag = False
        match = _KEY_RE.match(line)
        if not match:
            if current and line.strip() == "!override" and current not in found:
                found.append(current)
            continue
        indent = _indent_width(match.group("indent"))
        key = _unquote_key(match.group("key"))
        rest = match.group("rest")
        if rest.strip() in ("|", ">", "|-", ">-", "|+", ">+"):
            block_indent = indent
        if key == "services" and indent == 0:
            flow = _flow_services(rest)
            if flow:
                for name in flow:
                    if name not in found:
                        found.append(name)
                in_services = False
                service_indent = None
                current = None
                continue
            in_services = True
            services_indent = indent
            service_indent = None
            current = None
            continue
        if not in_services:
            continue
        if indent <= services_indent:
            in_services = False
            current = None
            service_indent = None
            continue
        if service_indent is None:
            service_indent = indent
        if indent == service_indent:
            current = key
            if _has_override_tag(rest) and current not in found:
                found.append(current)
            elif not rest.strip():
                pending_tag = True
            continue
        if current and indent > service_indent and _has_override_tag(rest) and current not in found:
            found.append(current)
        elif current and indent > service_indent and not rest.strip():
            pending_tag = True
    return found


def _image_version(ref):
    if not isinstance(ref, str) or not ref:
        return None
    text = ref.split("@", 1)[0]
    if ":" not in text:
        return None
    tag = text.rsplit(":", 1)[-1]
    if not tag or tag == "latest":
        return None
    if _VERSION_RE.fullmatch(tag):
        return tag
    return None


def _repository_of(ref):
    repo = (ref or "").split("@", 1)[0]
    return repo.rsplit(":", 1)[0] if ":" in repo else repo


def _product_name(rec):
    """`mega2` or `megaui` for a deployed service record, else None.

    Both the Compose service key and the image repository are inspected: the
    official templates name the UI services `megaui-next`, `megaui-collab` and
    `website-db-init`.
    """
    name = rec.get("name") or ""
    repo = _repository_of(rec.get("tag"))
    base = repo.rsplit("/", 1)[-1] if repo else ""
    if name == "mega2" or base == "mega2":
        return "mega2"
    if name in _MEGAUI_SERVICE_NAMES or base in _MEGAUI_REPOSITORIES:
        return "megaui"
    return None


def _candidate_versions(spec):
    """Distinct deployed versions per product, in first-seen order."""
    found = {"mega2": [], "megaui": []}
    for rec in _service_records(spec):
        product = _product_name(rec)
        if product is None:
            continue
        version = _image_version(rec.get("tag"))
        if version not in found[product]:
            found[product].append(version)
    return found


def _concrete_version(value):
    return isinstance(value, str) and _VERSION_RE.fullmatch(value) is not None


def _registry_host(ref):
    if not isinstance(ref, str) or "/" not in ref:
        return "docker.io"
    host = ref.split("/", 1)[0]
    if "." in host or ":" in host or host == "localhost":
        return host.split(":", 1)[0]
    return "docker.io"


def infer_registry_kind(spec):
    """Only the two product images decide the release channel.

    A mirrored sidecar such as a private Redis must not disable the public
    mega2/megaui pairing check.
    """
    kind = spec.get("registry_kind") if isinstance(spec, dict) else None
    if kind in ("private", "public"):
        return kind
    for rec in _service_records(spec if isinstance(spec, dict) else {}):
        if _product_name(rec) is None:
            continue
        if _registry_host(rec.get("tag")) not in _PUBLIC_REGISTRIES:
            return "private"
    return "public"


def _deployment_mode(spec):
    mode = spec.get("mode") if isinstance(spec, dict) else None
    if mode in ("storage", "storage-only"):
        return "storage-only"
    if mode == "megaui":
        return "megaui"
    records = _service_records(spec if isinstance(spec, dict) else {})
    names = {rec.get("name") for rec in records}
    if names & _MEGAUI_SERVICE_NAMES:
        return "megaui"
    if any(_product_name(rec) == "megaui" for rec in records):
        return "megaui"
    if records:
        return "storage-only"
    if mode:
        return mode
    return "megaui"


def pairing_for(spec):
    """Pair deployed tags with published stable mega2/megaui records.

    In megaui mode both deployed tags must be concrete stable versions.
    Ambiguous records are detected before the megaui tag narrows the match.
    """
    if not isinstance(spec, dict):
        spec = {}
    if infer_registry_kind(spec) == "private":
        return {"status": "not_applicable", "pairs": [], "reason": _PRIVATE_REASON}
    if _deployment_mode(spec) == "storage-only":
        return {"status": "not_applicable", "pairs": [], "reason": _STORAGE_REASON}
    found = _candidate_versions(spec)
    for product in ("mega2", "megaui"):
        versions = found[product]
        concrete = [item for item in versions if _concrete_version(item)]
        if len(concrete) > 1:
            return {
                "status": "unpaired",
                "pairs": [],
                "reason": "more than one deployed %s image version is pinned" % product,
            }
        if len(concrete) != 1:
            return {
                "status": "unpaired",
                "pairs": [],
                "reason": "the deployed %s tag is not a resolved stable version" % product,
            }
    mega2 = [item for item in found["mega2"] if _concrete_version(item)][0]
    megaui = [item for item in found["megaui"] if _concrete_version(item)][0]
    published = []
    seen = set()
    for item in spec.get("release_evidence") or []:
        if not isinstance(item, dict):
            continue
        left = item.get("mega2")
        right = item.get("megaui")
        if not _concrete_version(left) or not _concrete_version(right):
            continue
        key = (left, right)
        if key in seen:
            continue
        seen.add(key)
        published.append({"mega2": left, "megaui": right})
    same_mega2 = [item for item in published if item["mega2"] == mega2]
    distinct_ui = {item["megaui"] for item in same_mega2}
    if len(distinct_ui) > 1:
        return {
            "status": "unpaired",
            "pairs": [],
            "reason": "more than one published stable pair matches the deployed mega2 tag",
        }
    matched = [item for item in same_mega2 if item["megaui"] == megaui]
    if len(matched) == 1:
        return {"status": "paired", "pairs": matched, "reason": "deployed tag matches one published stable pair"}
    return {
        "status": "unpaired",
        "pairs": [],
        "reason": "no same-record stable pair matches the deployed mega2 and megaui tags",
    }


def _lookup_remote(registry, tag):
    """Primary remote digest for a tag, or None."""
    primary, _acceptable, _established = _remote_view(registry, tag)
    return primary


def _remote_view(registry, tag):
    """(primary digest, acceptable digests, comparison level established)."""
    if not tag or not isinstance(registry, dict) or tag not in registry:
        return None, [], False
    value = registry.get(tag)
    if isinstance(value, dict):
        primary = _normalize_digest(value.get("digest"))
        raw = value.get("candidates")
        if isinstance(raw, list):
            acceptable = []
            for item in raw:
                digest = _normalize_digest(item)
                if digest and digest not in acceptable:
                    acceptable.append(digest)
            if primary and primary not in acceptable:
                acceptable.append(primary)
            return primary, acceptable, bool(value.get("level_established", True))
        return primary, ([primary] if primary else []), primary is not None
    primary = _normalize_digest(value)
    return primary, ([primary] if primary else []), primary is not None


def _host_platform():
    system = platform.system().lower()
    machine = platform.machine().lower()
    arch = "amd64" if machine in ("x86_64", "amd64") else ("arm64" if machine in ("arm64", "aarch64") else machine)
    os_name = "darwin" if system == "darwin" else "linux"
    return "%s/%s" % (os_name, arch)


def comparable_digests(tag, platform_name, fetch):
    """Every remote digest a pin at the recorded platform may legitimately equal.

    A pin may be recorded at the index level (a tag pull records the index
    digest in ``RepoDigests``) or at the platform-child level, so both are
    acceptable. When the remote is a multi-arch index and no container
    platform is recorded, the comparison level cannot be established.
    """
    try:
        digest, body = fetch(str(tag).split("@", 1)[0])
    except Exception:
        return None, [], False
    top = _normalize_digest(digest)
    if not isinstance(body, dict) or not isinstance(body.get("manifests"), list):
        return top, ([top] if top else []), top is not None
    acceptable = [top] if top else []
    wanted = platform_name or ""
    if not wanted:
        return top, acceptable, False
    candidates = [wanted]
    if wanted.startswith("darwin/"):
        candidates.append("linux/" + wanted.split("/", 1)[1])
    matches = []
    for entry in body.get("manifests") or []:
        if not isinstance(entry, dict):
            continue
        plat = entry.get("platform") or {}
        current = "%s/%s" % (plat.get("os") or "", plat.get("architecture") or "")
        child = _normalize_digest(entry.get("digest"))
        if child and current in candidates and child not in matches:
            matches.append(child)
    for child in matches:
        if child not in acceptable:
            acceptable.append(child)
    established = len(matches) == 1
    primary = matches[0] if established else top
    return primary, acceptable, established


def comparable_remote(tag, platform_name, fetch):
    """Return the digest at the same descriptor level as a platform pin."""
    primary, _acceptable, established = comparable_digests(tag, platform_name, fetch)
    if not established:
        return None
    return primary


def _availability(rows):
    if any(row.get("changed") for row in rows):
        return True
    if not rows:
        return None
    if all(row.get("status") == "unavailable" for row in rows):
        return None
    return False


def update_check(spec, registry=None, official_compose=None, local_override=None, docker=None, root=None):
    """Read-only drift report.

    A missing remote or local digest is `unavailable`, not 'unchanged'.
    """
    if not isinstance(spec, dict):
        spec = {}
    if official_compose is None:
        official = spec.get("official_compose") if "official_compose" in spec else None
    else:
        official = official_compose
    if local_override is None:
        local = spec.get("local_override") if "local_override" in spec else ""
    else:
        local = local_override
    registry = {} if registry is None else registry
    rows = []
    for rec in _service_records(spec):
        local_digest = _normalize_digest(rec.get("repo_digest"))
        primary, acceptable, established = _remote_view(registry, rec.get("tag"))
        if local_digest is None:
            status = "unavailable"
            changed = False
            reason = _UNAVAILABLE_LOCAL
        elif not acceptable:
            status = "unavailable"
            changed = False
            reason = _UNAVAILABLE_REMOTE
        elif local_digest in acceptable:
            status = "unchanged"
            changed = False
            reason = None
        elif not established:
            status = "unavailable"
            changed = False
            reason = _UNAVAILABLE_LEVEL
        else:
            status = "changed"
            changed = True
            reason = None
        rows.append({
            "name": rec.get("name"),
            "local": local_digest,
            "remote": primary,
            "changed": changed,
            "status": status,
            "docker_status": "not_requested",
            "reason": reason,
        })
    available = _availability(rows)
    official_bytes = None
    if isinstance(official, bytes):
        official_bytes = official
    elif isinstance(official, str):
        official_bytes = official.encode("utf-8")
    baseline = spec.get("compose_baseline_sha256")
    if official_bytes is None or not isinstance(baseline, str) or not re.fullmatch(r"[0-9a-f]{64}", baseline):
        drift = None
        compose_status = "unavailable"
    else:
        digest = hashlib.sha256(official_bytes).hexdigest()
        drift = digest != baseline
        compose_status = "drift" if drift else "match"
    conflicts = services_with_override(local or "") if drift else []
    pairing_spec = dict(spec)
    pairing_spec["mode"] = _deployment_mode(spec)
    report = {
        "services": rows,
        "update_available": available,
        "compose_drift": drift,
        "compose_status": compose_status,
        "override_conflicts": conflicts,
        "pairing": pairing_for(pairing_spec),
        "marker": "UPDATE_CHECK_READONLY",
    }
    return report


def _read_bytes(path):
    """Bounded read. An oversized evidence file never enters memory whole."""
    path = Path(path)
    try:
        if path.is_symlink() or not path.is_file():
            return None
        with path.open("rb") as handle:
            data = handle.read(_READ_LIMIT + 1)
    except OSError:
        return None
    if len(data) > _READ_LIMIT:
        raise UpdateError("UPDATE_CHECK_EVIDENCE", "evidence file exceeds the read limit")
    return data


def _read_text(path):
    data = _read_bytes(path)
    if data is None:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeError:
        raise UpdateError("UPDATE_CHECK_EVIDENCE", "evidence file is not valid UTF-8")


def _load_json(path):
    text = _read_text(path)
    if text is None:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def _empty_report(reason):
    return {
        "services": [],
        "update_available": None,
        "compose_drift": None,
        "compose_status": "unavailable",
        "override_conflicts": [],
        "pairing": {"status": "unavailable", "pairs": [], "reason": reason},
        "marker": "UPDATE_CHECK_READONLY",
        "evidence_reason": reason,
    }


def deploy_dir():
    raw = os.environ.get("MEGA2_DEPLOY_DIR")
    if raw:
        return Path(raw)
    home = os.environ.get("HOME")
    if not home:
        return None
    return Path(home) / ".mega2"


def authority_root(project="mega2"):
    root = deploy_dir()
    if root is None:
        return None
    return root / "secrets" / project


def _saved_project(deploy):
    """`deployment.project_name` from the saved deploy-state.json, if any."""
    state = _load_json(Path(deploy) / "deploy-state.json")
    if not isinstance(state, dict):
        return None
    deployment = state.get("deployment")
    if not isinstance(deployment, dict):
        return None
    name = deployment.get("project_name")
    if isinstance(name, str) and _PROJECT_RE.fullmatch(name):
        return name
    return None


def _official_name(mode, platform_name):
    family = "macos-orbstack" if str(platform_name).startswith(("darwin", "macos")) else "linux"
    flavor = "storage-only" if mode == "storage-only" else "megaui"
    return "%s-%s-compose.yml" % (family, flavor)


def _official_roots():
    """Sources of the *current* official template.

    The deploy root and the authority root are excluded on purpose: the
    installer stores its deploy-time download there, and a deployed copy must
    never stand in for the current official template.
    """
    roots = []
    for item in (
        os.environ.get("MEGA2_OFFICIAL_COMPOSE_DIR"),
        os.environ.get("MEGA2_COMPOSE_DIR"),
        os.environ.get("MEGA2_INSTALL_ROOT"),
        Path.cwd(),
        Path(__file__).resolve().parents[3],
    ):
        if not item:
            continue
        path = Path(item)
        if path not in roots:
            roots.append(path)
    return roots


def _current_official(spec, authority=None, deploy=None):
    mode = _deployment_mode(spec)
    platform_name = spec.get("platform") or _host_platform()
    name = _official_name(mode, platform_name)
    for root in _official_roots():
        data = _read_bytes(root / name)
        if data is not None:
            return data, name
    return None, name


def _override_text(authority, deploy):
    parts = []
    roots = []
    for item in (os.environ.get("MEGA2_GATEWAY_DIR"), authority, deploy):
        if not item:
            continue
        path = Path(item)
        if path not in roots:
            roots.append(path)
    for root in roots:
        for name in _OVERRIDE_NAMES:
            text = _read_text(root / name)
            if text:
                parts.append(text)
        try:
            extras = sorted(root.glob("*override*.yml"))
        except OSError:
            extras = []
        for path in extras:
            if path.name in _OVERRIDE_NAMES:
                continue
            text = _read_text(path)
            if text:
                parts.append(text)
    return "\n".join(parts)


def build_spec_from_manifest(doc, authority, deploy):
    if not isinstance(doc, dict):
        raise UpdateError("UPDATE_CHECK_EVIDENCE", "manifest evidence is unavailable")
    project = doc.get("project") or "mega2"
    if not isinstance(project, str) or not _PROJECT_RE.fullmatch(project):
        raise UpdateError("UPDATE_CHECK_EVIDENCE", "manifest project identity is invalid")
    spec = {
        "project": project,
        "mode": doc.get("mode") or "",
        "platform": doc.get("platform") or "",
        "registry_kind": doc.get("registry_kind") or "",
        "release_evidence": doc.get("release_evidence") if isinstance(doc.get("release_evidence"), list) else [],
        "pinned_images": doc.get("pinned_images") if isinstance(doc.get("pinned_images"), dict) else {},
        "compose_baseline_sha256": doc.get("compose_baseline_sha256"),
    }
    if not isinstance(spec["compose_baseline_sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", spec["compose_baseline_sha256"] or ""):
        spec["compose_baseline_sha256"] = _recorded_baseline(authority, deploy)
    official, _name = _current_official(spec, authority, deploy)
    if official is not None:
        spec["official_compose"] = official
    spec["local_override"] = _override_text(authority, deploy)
    if not spec["release_evidence"]:
        for root in (authority, deploy):
            if root is None:
                continue
            loaded = _load_json(Path(root) / "release-evidence.json")
            if isinstance(loaded, list):
                spec["release_evidence"] = loaded
                break
    return spec


def _recorded_baseline(authority, deploy):
    for root in (authority, deploy):
        if root is None:
            continue
        text = _read_text(Path(root) / "compose-baseline.sha256")
        if text and re.fullmatch(r"[0-9a-f]{64}", text.strip()):
            return text.strip()
        stored = _read_bytes(Path(root) / "official-base-compose.yml")
        if stored is not None:
            return hashlib.sha256(stored).hexdigest()
    return None


def _default_docker_run(argv):
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=15)
    return proc.returncode


def _docker_status(rec, run=None):
    if os.environ.get("MEGA2_UPDATE_CHECK_DOCKER") != "1":
        return "not_requested"
    ref = rec.get("image_id") or rec.get("tag")
    if not ref:
        return "unavailable"
    runner = run or _default_docker_run
    try:
        code = runner(["docker", "image", "inspect", str(ref)])
    except (OSError, subprocess.TimeoutExpired):
        return "unavailable"
    return "present" if code == 0 else "missing"


def _locate_manifest():
    """Resolve the saved project scope, then the authority manifest.

    The legacy deploy-root manifest is used only when no project scope was
    saved and the authority manifest is genuinely absent.
    """
    deploy = deploy_dir()
    if deploy is None or not deploy.is_dir():
        return None, None, None
    saved = _saved_project(deploy)
    project = saved or "mega2"
    authority = deploy / "secrets" / project
    manifest = authority / "deployment-manifest.json"
    if manifest.is_file():
        return deploy, authority, manifest
    if saved is None:
        legacy = deploy / "deployment-manifest.json"
        if legacy.is_file():
            return deploy, deploy, legacy
    return deploy, authority, manifest


def _selected_project(authority, deploy):
    """Project name the selected authority directory stands for.

    A legacy deploy-root manifest carries no directory identity, so it is
    validated against its own recorded identity only.
    """
    if authority is None or deploy is None:
        return None
    if str(Path(authority).expanduser().absolute()) == str(Path(deploy).expanduser().absolute()):
        return None
    return Path(authority).name


def _load_manifest_document(path, authority, project=None):
    """Read and validate the manifest against the selected authority directory."""
    doc = _load_json(path)
    if not isinstance(doc, dict):
        raise UpdateError("UPDATE_CHECK_EVIDENCE", "manifest evidence is unavailable")
    from deploy_local.py.manifest import AuthorityError, validate_manifest

    try:
        validate_manifest(doc)
    except AuthorityError as exc:
        raise UpdateError("UPDATE_CHECK_EVIDENCE", "manifest evidence failed validation: %s" % exc.code)
    recorded_project = str(doc.get("project") or "")
    if not _PROJECT_RE.fullmatch(recorded_project):
        raise UpdateError("UPDATE_CHECK_EVIDENCE", "manifest project identity is invalid")
    if project is not None and recorded_project != project:
        raise UpdateError(
            "UPDATE_CHECK_EVIDENCE",
            "manifest project identity does not match the selected authority directory",
        )
    recorded = str(doc.get("authority_root") or "")
    selected = str(Path(authority).expanduser().absolute())
    if str(Path(recorded).expanduser().absolute()) != selected:
        raise UpdateError(
            "UPDATE_CHECK_EVIDENCE",
            "manifest authority_root does not match the selected authority directory",
        )
    return doc


def load_registry(roots, spec, fetch=None):
    registry = {}
    network = os.environ.get("MEGA2_UPDATE_CHECK_NETWORK") == "1"
    if not network:
        for root in roots:
            if root is None:
                continue
            loaded = _load_json(Path(root) / "registry-digests.json")
            if isinstance(loaded, dict):
                registry.update(loaded)
                break
        return registry
    if fetch is None:
        from deploy_local.py.platform_probe import registry_manifest as fetch
    for rec in _service_records(spec):
        tag = rec.get("tag")
        if not tag:
            continue
        # Only the recorded container platform selects a child. The checking
        # host never decides the image architecture.
        platform_name = rec.get("platform") or spec.get("platform") or ""
        primary, acceptable, established = comparable_digests(tag, platform_name, fetch)
        if primary or acceptable:
            registry[tag] = {
                "digest": primary,
                "candidates": acceptable,
                "level_established": established,
            }
    return registry


def _watched_paths(authority, manifest):
    paths = []
    if manifest is not None:
        paths.append(Path(manifest))
    if authority is not None:
        paths.append(Path(authority) / "active-tags.json")
        try:
            paths.extend(sorted(Path(authority).glob("*-fence-state.json")))
        except OSError:
            pass
    return paths


def _snapshot_entry(path):
    path = Path(path)
    try:
        if path.is_symlink() or not path.is_file():
            return None
        with path.open("rb") as handle:
            head = handle.read(_READ_LIMIT + 1)
            size = os.fstat(handle.fileno()).st_size
    except OSError:
        return None
    return {"size": size, "read": len(head), "sha256": hashlib.sha256(head).hexdigest()}


def _evidence_snapshot(paths):
    found = {}
    for path in paths:
        found[str(path)] = _snapshot_entry(path)
    return found


def _install_write_audit():
    """Record every write-mode open this process performs under the deploy root."""
    global _AUDIT_INSTALLED
    if _AUDIT_INSTALLED:
        return
    _AUDIT_INSTALLED = True

    def _hook(event, args):
        if event != "open" or not _AUDIT_ROOTS:
            return
        target = args[0] if args else None
        mode = args[1] if len(args) > 1 else None
        flags = args[2] if len(args) > 2 else None
        if isinstance(target, int):
            return
        writing = isinstance(mode, str) and any(char in mode for char in "wax+")
        if isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
            writing = True
        if not writing:
            return
        try:
            resolved = str(Path(str(target)).absolute())
        except (OSError, ValueError):
            return
        for root in _AUDIT_ROOTS:
            if resolved == root or resolved.startswith(root + os.sep):
                _WRITE_AUDIT.append(resolved)
                return

    sys.addaudithook(_hook)


def run_deployment_check(during=None, docker_run=None):
    """CLI entry. Missing deployment evidence still prints the read-only marker."""
    deploy, authority, manifest = _locate_manifest()
    if deploy is None:
        return _empty_report("no deployment directory is configured")
    if not deploy.is_dir():
        return _empty_report("deployment directory is not available")
    _AUDIT_ROOTS.append(str(Path(deploy).expanduser().absolute()))
    try:
        _install_write_audit()
        mark = len(_WRITE_AUDIT)
        before = _evidence_snapshot(_watched_paths(authority, manifest))
        if manifest is None or not manifest.is_file():
            report = _empty_report("deployment manifest evidence is unavailable")
        else:
            doc = _load_manifest_document(manifest, authority, _selected_project(authority, deploy))
            spec = build_spec_from_manifest(doc, authority, deploy)
            registry = load_registry((authority, deploy), spec)
            report = update_check(spec, registry=registry)
            by_name = {rec.get("name"): rec for rec in _service_records(spec)}
            for row in report.get("services") or []:
                row["docker_status"] = _docker_status(by_name.get(row.get("name")) or {}, run=docker_run)
        if during is not None:
            during()
        after = _evidence_snapshot(_watched_paths(authority, manifest))
        self_writes = _WRITE_AUDIT[mark:]
        if self_writes:
            raise UpdateError("UPDATE_CHECK_MUTATED", "check wrote deployment evidence")
        changed = sorted(
            path for path in set(before) | set(after)
            if before.get(path) != after.get(path)
        )
        if changed:
            report["concurrent_change"] = changed
        return report
    finally:
        if _AUDIT_ROOTS:
            _AUDIT_ROOTS.pop()


if __name__ == "__main__":
    raise SystemExit(main())
