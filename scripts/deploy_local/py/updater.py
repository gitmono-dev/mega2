"""Update state machine for deploy-local.

`cli` is the only gate. `update --check` opens at DL-32. A non-check `update`
stays closed until DL-77. DL-21 adds the read-only preflight used before any
later write phase.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit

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


PHASES = (
    "prepared",
    "updating_intent",
    "fencing_services_and_db",
    "stage_b_mutating",
    "writes-open",
)
SERVICE_FIELDS = (
    "name",
    "id",
    "image",
    "image_id",
    "state",
    "status",
    "running",
    "restart_policy",
    "restart_count",
    "exit_code",
    "started_at",
)
FENCE_NAME = "update-fence-state.json"


def _manifest():
    from deploy_local.py import manifest as mf
    return mf


ROLE_SUPER_SQL = "SELECT rolsuper AS rolsuper FROM pg_catalog.pg_roles WHERE rolname = %s"
ROLE_OID_SQL = "SELECT oid AS oid FROM pg_catalog.pg_roles WHERE rolname = %s"
ROLE_SIGNAL_SQL = (
    "SELECT pg_has_role(%s, 'pg_signal_backend', 'USAGE') AS signal FROM pg_catalog.pg_roles "
    "WHERE rolname = %s"
)
DIRECT_CONNECT_SQL = (
    "SELECT d.datname AS db, "
    "EXISTS(SELECT 1 FROM aclexplode(COALESCE(d.datacl, acldefault('d', d.datdba))) a "
    "WHERE a.privilege_type = 'CONNECT' AND a.grantee = 0) AS public_connect, "
    "ARRAY(SELECT DISTINCT a.grantee::bigint FROM aclexplode(COALESCE(d.datacl, acldefault('d', d.datdba))) a "
    "WHERE a.privilege_type = 'CONNECT' AND a.grantee <> 0 ORDER BY 1) AS direct_oids, "
    "(SELECT r.oid FROM pg_catalog.pg_roles r WHERE r.rolname = %s) AS role_oid "
    "FROM pg_catalog.pg_database d WHERE d.datname = %s"
)
SCHEMA_CREATE_SQL = "SELECT has_schema_privilege(%s, 'public', 'CREATE') AS create_priv"
B_SESSION_SQL = "SELECT usename, datname FROM pg_stat_activity WHERE datname = %s"
ROLE_NAME_SQL = "SELECT rolname AS role FROM pg_catalog.pg_roles WHERE oid = %s"
B_SETTINGS_SQL = (
    "SELECT setrole, setconfig FROM pg_db_role_setting "
    "WHERE setdatabase = (SELECT oid FROM pg_catalog.pg_database WHERE datname = %s)"
)
B_DEPEND_SQL = (
    "SELECT DISTINCT pg_get_userbyid(refobjid) AS role FROM pg_shdepend "
    "WHERE dbid = (SELECT oid FROM pg_catalog.pg_database WHERE datname = %s) "
    "AND refclassid = 'pg_authid'::regclass"
)
CONNECT_PROBE_SQL = "SELECT 1 AS ok"
CURRENT_IDENTITY_SQL = "SELECT current_user AS role, current_database() AS db"
DATABASE_CATALOG_SQL = (
    "SELECT d.datname AS db, d.oid AS db_oid, pg_get_userbyid(d.datdba) AS owner, "
    "d.datacl AS datacl FROM pg_catalog.pg_database d"
)
MEMBERSHIP_SQL = (
    "SELECT pg_get_userbyid(m.roleid) AS parent, pg_get_userbyid(m.member) AS member, "
    "m.admin_option AS admin, pg_has_role(m.member, m.roleid, 'USAGE') AS inherit "
    "FROM pg_catalog.pg_auth_members m"
)
DSN_CONFLICTING_QUERY_PARAMS = frozenset({
    "host", "hostaddr", "port", "dbname", "user", "password",
    "passfile", "service", "options", "target_session_attrs",
})

MUTATING_DOCKER_HEADS = {"run", "rm", "start", "stop", "tag", "pull", "rmi", "update"}


def illegal_skip_pre_backup(argv):
    for item in argv or []:
        text = str(item)
        if text == "--skip-pre-backup" or text.startswith("--skip-pre-backup="):
            return True
    return False


def _strict_unquote(value):
    try:
        return unquote(value or "", errors="strict")
    except (UnicodeDecodeError, ValueError) as exc:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "migrator url syntax is not usable") from exc


def parse_pg_dsn(url):
    if not isinstance(url, str) or not url:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "migrator url syntax is not usable")
    if "\n" in url or "\r" in url or any(char.isspace() for char in url):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "migrator url syntax is not usable")
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError as exc:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "migrator url syntax is not usable") from exc
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("postgresql", "postgres"):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "migrator url syntax is not usable")
    if parsed.query:
        for qkey, _qval in parse_qsl(parsed.query, keep_blank_values=True):
            norm = qkey.strip().lower()
            if norm in DSN_CONFLICTING_QUERY_PARAMS or norm.startswith("options["):
                raise UpdateError("UPDATE_PRECHECK_FAILED", "migrator url query overrides identity or target")
    host = parsed.hostname
    database = _strict_unquote((parsed.path or "").lstrip("/"))
    user = _strict_unquote(parsed.username or "")
    if not host or not database or not user:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "migrator url syntax is not usable")
    if "/" in database:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "migrator url syntax is not usable")
    if port is None:
        port = 5432
    if not (1 <= int(port) <= 65535):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "migrator url syntax is not usable")
    return {
        "scheme": scheme,
        "user": user,
        "host": host.lower(),
        "port": int(port),
        "database": database,
        "query": parsed.query or "",
    }


def dsn_identity(url):
    parsed = parse_pg_dsn(url)
    return (parsed["user"], parsed["host"], parsed["port"], parsed["database"])


def validate_migrator_url(url):
    parse_pg_dsn(url)
    return True


def _cell(row, key, index):
    if isinstance(row, dict):
        if key not in row:
            raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "catalog row is missing %s" % key)
        return row[key]
    if isinstance(row, (list, tuple)):
        if index >= len(row):
            raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "catalog row is truncated")
        return row[index]
    raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "catalog row is malformed")


def _require_pg(pg):
    if pg is None or not hasattr(pg, "query"):
        raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "postgresql adapter is required")
    return pg


def pg_query(pg, sql, params):
    adapter = _require_pg(pg)
    try:
        rows = adapter.query(sql, params)
    except UpdateError:
        raise
    except Exception as exc:
        raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", str(exc)) from exc
    if rows is None or not isinstance(rows, (list, tuple)):
        raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "catalog query returned no usable rows")
    return list(rows)


def require_one_row(rows, what):
    if len(rows) != 1:
        raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "%s evidence is missing" % what)
    row = rows[0]
    if row is None or row == {} or row == [] or row == ():
        raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "%s evidence is malformed" % what)
    return row


def require_bool(value, what):
    if value is True:
        return True
    if value is False:
        return False
    raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "%s is not a boolean" % what)


def _as_oid_list(value):
    if value is None:
        raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "direct CONNECT oid list is missing")
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("{") and text.endswith("}"):
            inner = text[1:-1].strip()
            if not inner:
                return []
            parts = [item.strip() for item in inner.split(",") if item.strip()]
            try:
                return [int(item) for item in parts]
            except ValueError as exc:
                raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "direct CONNECT oid list is malformed") from exc
        raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "direct CONNECT oid list is malformed")
    if isinstance(value, (list, tuple)):
        out = []
        for item in value:
            try:
                out.append(int(item))
            except (TypeError, ValueError) as exc:
                raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "direct CONNECT oid list is malformed") from exc
        return out
    raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "direct CONNECT oid list is malformed")


def _secrets():
    from deploy_local.py import secrets_mgr as sm
    return sm


def _unescape_array_element(item):
    """Undo PostgreSQL array_out quoting. Leave a bare ACL item unchanged."""
    if len(item) < 2 or item[0] != '"' or item[-1] != '"':
        return item
    backslashes = 0
    index = len(item) - 2
    while index >= 0 and item[index] == "\\":
        backslashes += 1
        index -= 1
    if backslashes % 2 == 1:
        return item
    inner = item[1:-1]
    out = []
    escaped = False
    for char in inner:
        if escaped:
            out.append(char)
            escaped = False
            continue
        if char == "\\":
            escaped = True
            continue
        out.append(char)
    if escaped:
        raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "database ACL evidence is malformed")
    return "".join(out)


def _split_acl_text(text):
    # PostgreSQL array_out quotes an element and escapes inner quotes as \".
    items = []
    current = []
    quoted = False
    escaped = False
    for char in text or "":
        if escaped:
            current.append(char)
            escaped = False
            continue
        if char == "\\":
            current.append(char)
            escaped = True
            continue
        if char == '"':
            quoted = not quoted
            current.append(char)
            continue
        if char == "," and not quoted:
            item = "".join(current).strip()
            if item:
                items.append(_unescape_array_element(item))
            current = []
            continue
        current.append(char)
    if quoted or escaped:
        raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "database ACL evidence is malformed")
    item = "".join(current).strip()
    if item:
        items.append(_unescape_array_element(item))
    return items


def _acl_entry_complete(item):
    """A readable ACL item names a grantee, privileges, and a grantor."""
    if not isinstance(item, str) or "=" not in item:
        return False
    if item.startswith('"'):
        index = 1
        while index < len(item):
            if item[index] == '"':
                if index + 1 < len(item) and item[index + 1] == '"':
                    index += 2
                    continue
                break
            index += 1
        if index >= len(item) or item[index] != '"' or index + 1 >= len(item) or item[index + 1] != "=":
            return False
        rest = item[index + 2:]
    else:
        grantee, _, rest = item.partition("=")
        if not grantee and not rest:
            return False
    privs, sep, grantor = rest.partition("/")
    return bool(sep) and privs != "" and grantor != ""


def _normalize_datacl(datacl):
    """Return a JSON-list ACL, None for SQL NULL default ACL, or fail closed."""
    if datacl is None:
        return None
    if isinstance(datacl, list):
        items = [_unescape_array_element(item) if isinstance(item, str) and "\\" in item else item for item in datacl]
        if any(not _acl_entry_complete(item) for item in items):
            raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "database ACL evidence is malformed")
        return items
    if isinstance(datacl, str):
        text = datacl.strip()
        if not text or text.upper() == "NULL":
            raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "database ACL evidence is missing")
        if text.startswith("[") and text.endswith("]"):
            try:
                loaded = json.loads(text)
            except ValueError as exc:
                raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "database ACL evidence is malformed") from exc
            return _normalize_datacl(loaded)
        if text.startswith("{") and text.endswith("}"):
            inner = text[1:-1].strip()
            if not inner:
                return []
            items = _split_acl_text(inner)
            if any(not _acl_entry_complete(item) for item in items):
                raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "database ACL evidence is malformed")
            return items
        raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "database ACL evidence is malformed")
    raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "database ACL evidence is malformed")


def _acl_roles(datacl):
    normalized = _normalize_datacl(datacl)
    if normalized is None:
        return set()
    roles = set()
    for item in normalized:
        if not _acl_entry_complete(item):
            raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "database ACL evidence is malformed")
        if item.startswith('"'):
            index = 1
            chars = []
            while index < len(item):
                if item[index] == '"':
                    if index + 1 < len(item) and item[index + 1] == '"':
                        chars.append('"')
                        index += 2
                        continue
                    index += 1
                    break
                chars.append(item[index])
                index += 1
            grantee = "".join(chars)
        else:
            grantee = item.partition("=")[0]
        if grantee:
            roles.add(grantee)
    return roles


def resolve_admin_role(spec):
    urls = spec.get("external_admin_urls")
    managed = list(spec.get("managed_dbs") or [])
    if not managed:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "managed database configuration is empty")
    if not isinstance(urls, dict) or not urls:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "external administrator configuration is empty")
    mode = spec.get("mode") or "megaui"
    url = urls.get(mode)
    if not isinstance(url, str) or not url:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "active mode administrator URL is missing")
    parsed = parse_pg_dsn(url)
    admin = parsed["user"]
    control = spec.get("control_role")
    if control and control != admin:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "configured control role does not match the active administrator")
    return admin, parsed


def pg_query_in(pg, database, sql, params):
    adapter = _require_pg(pg)
    query_in = getattr(adapter, "query_in", None)
    if not callable(query_in):
        raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "database-scoped catalog query is required")
    try:
        rows = query_in(database, sql, params)
    except UpdateError:
        raise
    except Exception as exc:
        raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", str(exc)) from exc
    if rows is None or not isinstance(rows, (list, tuple)):
        raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "catalog query returned no usable rows")
    return list(rows)


def prove_connected_identity(pg, expected_role, expected_db=None):
    rows = pg_query(pg, CURRENT_IDENTITY_SQL, [])
    row = require_one_row(rows, "connected identity")
    role = _cell(row, "role", 0)
    database = _cell(row, "db", 1)
    if role != expected_role:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "connected role does not match the configured administrator")
    if expected_db is not None and database != expected_db:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "connected database does not match the configured target")
    return role


def prove_control_catalog(pg, spec):
    control, admin_parsed = resolve_admin_role(spec)
    prove_connected_identity(pg, control)
    rows = pg_query(pg, ROLE_SUPER_SQL, [control])
    row = require_one_row(rows, "control role")
    if require_bool(_cell(row, "rolsuper", 0), "rolsuper"):
        raise UpdateError("CONTROL_ROLE_IS_SUPERUSER", "control role must not be superuser")
    rows = pg_query(pg, ROLE_SIGNAL_SQL, [control, control])
    row = require_one_row(rows, "pg_signal_backend")
    if not require_bool(_cell(row, "signal", 0), "pg_signal_backend"):
        raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "control role lacks pg_signal_backend")
    migrator_role = None
    mig_dsn = spec.get("migrator_dsn")
    if isinstance(mig_dsn, str) and mig_dsn:
        migrator_role = parse_pg_dsn(mig_dsn)["user"]
    connect_roles = [control]
    if migrator_role and migrator_role not in connect_roles:
        connect_roles.append(migrator_role)
    optional = spec.get("external_mega2_migrator_url")
    if optional:
        optional_role = parse_pg_dsn(optional)["user"]
        if optional_role not in connect_roles:
            connect_roles.append(optional_role)
    export_url = spec.get("external_export_url")
    if isinstance(export_url, str) and export_url:
        export_role = parse_pg_dsn(export_url)["user"]
    else:
        export_role = control
    if export_role not in connect_roles:
        connect_roles.append(export_role)
    db_init_url = spec.get("external_db_init_admin_url")
    if isinstance(db_init_url, str) and db_init_url:
        db_init_role = parse_pg_dsn(db_init_url)["user"]
        if db_init_role not in connect_roles:
            connect_roles.append(db_init_role)
    managed_dbs = list(spec.get("managed_dbs") or [])
    for role in connect_roles:
        oid_rows = pg_query(pg, ROLE_OID_SQL, [role])
        oid_row = require_one_row(oid_rows, "role oid")
        try:
            role_oid = int(_cell(oid_row, "oid", 0))
        except (TypeError, ValueError) as exc:
            raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "role oid is malformed") from exc
        for db in managed_dbs:
            rows = pg_query(pg, DIRECT_CONNECT_SQL, [role, db])
            row = require_one_row(rows, "direct CONNECT")
            public_connect = _cell(row, "public_connect", 1)
            if public_connect is not True and public_connect is not False:
                raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "PUBLIC CONNECT evidence is malformed")
            direct = _as_oid_list(_cell(row, "direct_oids", 2))
            observed_db = _cell(row, "db", 0)
            observed_oid = _cell(row, "role_oid", 3)
            if observed_db != db:
                raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "direct CONNECT database identity mismatch")
            try:
                if int(observed_oid) != role_oid:
                    raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "direct CONNECT role OID mismatch")
            except (TypeError, ValueError) as exc:
                raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "direct CONNECT role OID is malformed") from exc
            if role_oid not in direct:
                raise UpdateError(
                    "BACKUP_CONSISTENCY_UNPROVABLE",
                    "%s lacks explicit non-inherited CONNECT on %s" % (role, db),
                )
    business_roles = list(spec.get("managed_roles") or [])
    if not business_roles:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "managed role configuration is empty")
    for role, db in business_targets(spec):
        rows = pg_query_in(pg, db, SCHEMA_CREATE_SQL, [role])
        row = require_one_row(rows, "schema CREATE")
        if not require_bool(_cell(row, "create_priv", 0), "schema CREATE"):
            raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "%s lacks schema CREATE on %s" % (role, db))
    prove_database_b(pg, spec, admin=control)
    return admin_parsed


def business_targets(spec):
    """Each business role is checked only on its configured target database."""
    explicit = spec.get("business_targets")
    pairs = []
    if isinstance(explicit, (list, tuple)) and explicit:
        for item in explicit:
            if isinstance(item, dict):
                role, db = item.get("role"), item.get("database")
            elif isinstance(item, (list, tuple)) and len(item) == 2:
                role, db = item
            else:
                raise UpdateError("UPDATE_PRECHECK_FAILED", "business target mapping is malformed")
            if not isinstance(role, str) or not role or not isinstance(db, str) or not db:
                raise UpdateError("UPDATE_PRECHECK_FAILED", "business target mapping is malformed")
            pairs.append((role, db))
        return pairs
    for key in ("business_dsn", "external_mega2_url", "megaui_dsn", "external_megaui_url", "views_dsn", "external_views_url"):
        url = spec.get(key)
        if isinstance(url, str) and url:
            parsed = parse_pg_dsn(url)
            pair = (parsed["user"], parsed["database"])
            if pair not in pairs:
                pairs.append(pair)
    if pairs:
        return pairs
    roles = list(spec.get("managed_roles") or [])
    dbs = list(spec.get("managed_dbs") or [])
    if len(roles) == 1 and dbs:
        return [(roles[0], dbs[0])]
    if len(roles) == len(dbs) and roles:
        return list(zip(roles, dbs))
    raise UpdateError("UPDATE_PRECHECK_FAILED", "business role target database is not configured")


def _role_oid_map(pg, names):
    mapping = {}
    for name in sorted(set(names)):
        if not name:
            continue
        rows = pg_query(pg, ROLE_OID_SQL, [name])
        if not rows:
            continue
        row = require_one_row(rows, "role oid")
        try:
            mapping[int(_cell(row, "oid", 0))] = name
        except (TypeError, ValueError) as exc:
            raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "role oid is malformed") from exc
    return mapping


def _database_settings(pg, name):
    rows = pg_query(pg, B_SETTINGS_SQL, [name])
    found = []
    pending = list(rows)
    while pending:
        row = pending.pop(0)
        if isinstance(row, dict) and ("role" in row or "setrole" in row):
            role = row.get("setrole", row.get("role"))
            config = row.get("setconfig", row.get("config"))
        elif isinstance(row, (list, tuple)) and len(row) == 1 and isinstance(row[0], (list, tuple)):
            pending = list(row[0]) + pending
            continue
        elif isinstance(row, (list, tuple)) and len(row) >= 2 and not isinstance(row[0], (list, tuple, dict)):
            role, config = row[0], row[1]
        elif isinstance(row, (list, tuple)) and row and isinstance(row[0], dict):
            pending = list(row) + pending
            continue
        elif row in (None, [], ()):
            continue
        else:
            raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "database role setting evidence is malformed")
        try:
            role = int(role)
        except (TypeError, ValueError) as exc:
            raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "database role setting oid is malformed") from exc
        found.append({"role": role, "config": config})
    return found


def _database_dependencies(pg, name):
    rows = pg_query(pg, B_DEPEND_SQL, [name])
    found = []
    for row in rows:
        role = _cell(row, "role", 0)
        if role is None:
            continue
        if not isinstance(role, str) or not role:
            raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "database dependency evidence is malformed")
        found.append(role)
    return found


def prove_database_b(pg, spec, admin=None):
    managed_roles = list(spec.get("managed_roles") or [])
    managed_dbs = set(spec.get("managed_dbs") or [])
    admin = admin or spec.get("control_role")
    catalog_rows = pg_query(pg, DATABASE_CATALOG_SQL, [])
    if not catalog_rows:
        raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "database catalog evidence is missing")
    instances = {}
    names = set()
    for item in catalog_rows:
        name = _cell(item, "db", 0)
        if not isinstance(name, str) or not name:
            raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "database catalog row is malformed")
        names.add(name)
        if name in managed_dbs or name == "postgres":
            continue
        acl = _normalize_datacl(_cell(item, "datacl", 3))
        owner = _cell(item, "owner", 2)
        if owner is not None and not isinstance(owner, str):
            raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "database owner evidence is malformed")
        grantees = set() if acl is None else _acl_roles(acl)
        session_rows = pg_query(pg, B_SESSION_SQL, [name])
        active = []
        for session in session_rows:
            user = _cell(session, "usename", 0)
            datname = _cell(session, "datname", 1)
            if user in managed_roles and datname == name:
                raise UpdateError("MANAGED_ROLE_ON_FOREIGN_DB", "managed role has a live session on unrelated database B")
            if isinstance(user, str) and user:
                active.append(user)
        instances[name] = {
            "owner": owner,
            "acl": acl,
            "settings": _database_settings(pg, name),
            "active": active,
            "dependencies": _database_dependencies(pg, name),
            "direct_oids": [],
            "grantee_oids": [],
            "datallowconn": True,
            "datconnlimit": -1,
            "public_connect": False,
            "_grantees": grantees,
        }
    member_rows = pg_query(pg, MEMBERSHIP_SQL, [])
    members = []
    role_names = set(managed_roles) | ({admin} if admin else set())
    for item in member_rows:
        parent = _cell(item, "parent", 0)
        member = _cell(item, "member", 1)
        inherit = _cell(item, "inherit", 3)
        admin_option = _cell(item, "admin", 2)
        if not isinstance(parent, str) or not isinstance(member, str):
            raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "membership evidence is malformed")
        if inherit is not True and inherit is not False:
            raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "membership inheritance evidence is malformed")
        members.append({"parent": parent, "member": member, "inherit": inherit, "admin": admin_option is True})
        role_names.add(parent)
        role_names.add(member)
    for row in instances.values():
        role_names.update(row["_grantees"])
        role_names.update(row.get("dependencies") or [])
        if row.get("owner"):
            role_names.add(row["owner"])
    setting_oids = set()
    for row in instances.values():
        for entry in row.get("settings") or []:
            if entry.get("role") not in (None, 0):
                setting_oids.add(entry["role"])
    oid_to_role = _role_oid_map(pg, role_names)
    for oid in sorted(setting_oids):
        if oid in oid_to_role:
            continue
        rows = pg_query(pg, ROLE_NAME_SQL, [oid])
        row = require_one_row(rows, "setting role")
        name = _cell(row, "role", 0)
        if not isinstance(name, str) or not name:
            raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "database role setting name is malformed")
        oid_to_role[oid] = name
        role_names.add(name)
    name_to_oid = {name: oid for oid, name in oid_to_role.items()}
    for row in instances.values():
        oids = []
        for grantee in row.pop("_grantees"):
            if grantee in ("", "public"):
                continue
            oid = name_to_oid.get(grantee)
            if oid is None:
                # Keep the ACL name visible to the DL-85 grantee reader even
                # when the role OID is absent from this catalog snapshot.
                continue
            oids.append(oid)
        row["direct_oids"] = list(oids)
        row["grantee_oids"] = list(oids)
    sm = _secrets()
    try:
        sm._check_unrelated_dbs(
            instances,
            managed_dbs,
            sm.inherited(set(managed_roles), members),
            members=members,
            admin=admin,
            managed=tuple(managed_roles),
            oid_to_role=oid_to_role,
        )
    except sm.Refusal as exc:
        if exc.code == "EXTERNAL_PG_SHARED_ROLE":
            raise UpdateError("MANAGED_ROLE_ON_FOREIGN_DB", "managed role landed on an unrelated database") from exc
        raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", exc.code) from exc


def _migrator_factory(pg, injected):
    if callable(injected):
        return injected
    factory = getattr(pg, "migrator_connect", None)
    if callable(factory):
        return factory
    return None


def prove_migrator_connectivity(pg, parsed, dsn, factory):
    if not callable(factory):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "migrator connectivity factory is required")
    try:
        connection = factory(dsn)
    except UpdateError:
        raise
    except Exception as exc:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "external_mega2_migrator_url is unreachable") from exc
    if connection is None or not hasattr(connection, "query"):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "migrator connectivity evidence is missing")
    try:
        rows = connection.query(CURRENT_IDENTITY_SQL, [])
    except UpdateError:
        raise
    except Exception as exc:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "external_mega2_migrator_url is unreachable") from exc
    if not isinstance(rows, (list, tuple)) or len(rows) != 1:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "migrator identity evidence is missing")
    row = rows[0]
    role = _cell(row, "role", 0)
    database = _cell(row, "db", 1)
    if role != parsed["user"] or database != parsed["database"]:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "migrator connection identity does not match the URL")
    try:
        probe = connection.query(CONNECT_PROBE_SQL, [])
    except UpdateError:
        raise
    except Exception as exc:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "external_mega2_migrator_url is unreachable") from exc
    if not isinstance(probe, (list, tuple)) or not probe:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "migrator connectivity probe failed")


def _dsn_role(url):
    if not isinstance(url, str) or not url:
        return None
    try:
        return parse_pg_dsn(url)["user"]
    except UpdateError:
        return None


def collect_control_and_migrator_roles(spec):
    roles = set()
    try:
        admin, _parsed = resolve_admin_role(spec)
        roles.add(admin)
    except UpdateError:
        if spec.get("control_role"):
            roles.add(spec["control_role"])
    for key in ("migrator_dsn", "external_mega2_migrator_url", "external_export_url", "external_db_init_admin_url"):
        role = _dsn_role(spec.get(key))
        if role:
            roles.add(role)
    if not spec.get("external_export_url"):
        try:
            admin, _parsed = resolve_admin_role(spec)
            roles.add(admin)
        except UpdateError:
            if spec.get("control_role"):
                roles.add(spec["control_role"])
    return roles


def reject_migrator_cycles(spec, parsed):
    identity = (parsed["user"], parsed["host"], parsed["port"], parsed["database"])
    candidates = [spec.get("business_dsn"), spec.get("migrator_dsn")]
    candidates.extend((spec.get("external_admin_urls") or {}).values())
    for other in candidates:
        if not other:
            continue
        try:
            other_identity = dsn_identity(other)
        except UpdateError as exc:
            raise UpdateError(
                "UPDATE_PRECHECK_FAILED",
                "migrator cycle check could not parse a configured DSN",
            ) from exc
        if other_identity == identity:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "external_mega2_migrator_url must not be cyclic")


def inspect_update_authority(mf, spec, root, docker):
    manifest = Path(root) / "deployment-manifest.json"
    resume_tx = spec.get("resume_tx_id")
    try:
        info = mf.inspect_local_write_authority(
            manifest if manifest.exists() else None,
            "update",
            read_only=True,
            docker=docker,
            authority_root=root,
            project=spec["project"],
            expected_tx=resume_tx,
        )
    except Exception as exc:
        code = getattr(exc, "code", None) or "WRITE_AUTHORITY_FENCED"
        raise UpdateError(code, str(exc)) from exc
    if not info.get("allowed"):
        err = info.get("error") or {}
        raise UpdateError(err.get("code") or "WRITE_AUTHORITY_FENCED", err.get("message") or "authority refused")
    return info


def residual_names(root, project=None, expected_tx=None):
    root = Path(root)
    names = []
    if not root.is_dir():
        return names
    mf = _manifest()
    proven = False
    for path in sorted(root.glob("*-fence-state.json")):
        if path.name == FENCE_NAME:
            if mf._proven_update_fence(path, project=project, expected_tx=expected_tx):
                proven = True
                continue
            names.append(path.name)
            continue
        names.append(path.name)
    owned = set()
    if proven and isinstance(expected_tx, str) and expected_tx:
        owned.add("rollback-compose-%s.yml" % expected_tx)
        owned.add("candidate-compose-%s.yml" % expected_tx)
    for pattern in ("rollback-compose-*.yml", "candidate-compose-*.yml"):
        for path in sorted(root.glob(pattern)):
            if path.name in owned:
                continue
            names.append(path.name)
    return names


def acquire_root_lock(root):
    path = Path(root) / ".lock"
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags, 0o600)
    except OSError as exc:
        raise UpdateError("AUTHORITY_CONFLICT", "authority root lock could not be opened") from exc
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        os.close(fd)
        raise UpdateError("AUTHORITY_CONFLICT", "authority root lock is held") from exc
    return fd


def release_root_lock(fd):
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def observed_lock_acquires(docker, before_calls):
    if docker is None:
        return 0
    count = 0
    for call in list(getattr(docker, "calls", []) or [])[before_calls:]:
        if call and call[0] == "run" and "--name" in call:
            name = call[call.index("--name") + 1]
            if str(name).startswith("mega2-lock-"):
                count += 1
    return count


def lock_owner(mf, root):
    ident = mf.host_identity()
    pid = os.getpid()
    _exists, starttime = mf.process_state(pid)
    return {
        "host_id": ident.get("host_id") or "",
        "boot_id": ident.get("boot_id") or "",
        "pid": pid,
        "pid_starttime": "" if starttime is None else str(starttime),
        "authority_root": str(root),
    }


def mutating_docker_calls(docker):
    found = []
    for call in list(getattr(docker, "calls", []) or []):
        if not call:
            continue
        if call[0] in MUTATING_DOCKER_HEADS:
            found.append(call)
        elif call[0] == "volume" and len(call) > 1 and call[1] in ("create", "rm"):
            found.append(call)
        elif call[0] == "image" and len(call) > 1 and call[1] in ("tag", "pull", "rm"):
            found.append(call)
    return found


def _run_external_proofs(spec, pg, migrator_connect):
    managed_roles = set(spec.get("managed_roles") or [])
    control_and_migrator = collect_control_and_migrator_roles(spec)
    if managed_roles & control_and_migrator:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "managed_roles overlaps control/migrator roles")
    url = spec.get("external_mega2_migrator_url")
    parsed_url = None
    if url:
        parsed_url = parse_pg_dsn(url)
        reject_migrator_cycles(spec, parsed_url)
        if parsed_url["user"] in managed_roles:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "external_mega2_migrator_url overlaps managed roles")
        prove_migrator_connectivity(pg, parsed_url, url, _migrator_factory(pg, migrator_connect))
    resolve_admin_role(spec)
    prove_control_catalog(pg, spec)


def precheck_foundations(spec, root, docker, pg, argv=None, dry_run=False, *, migrator_connect=None):
    """DL-21 read-only prechecks. Adoption is the last step and is not dry-run."""
    argv = list(argv or [])
    if illegal_skip_pre_backup(argv):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "pre-backup bypass is illegal")
    root = Path(root)
    mf = _manifest()
    resume_tx = spec.get("resume_tx_id")
    leftover = residual_names(root, project=spec.get("project"), expected_tx=resume_tx)
    if leftover:
        raise UpdateError("RESIDUAL_FENCE_STATE", leftover[0])
    if docker is None:
        raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "docker client is required for update precheck")
    docker_before = len(getattr(docker, "calls", []) or [])
    info = inspect_update_authority(mf, spec, root, docker)
    _run_external_proofs(spec, pg, migrator_connect)
    if dry_run:
        return {
            "dry_run": True,
            "write_locks": observed_lock_acquires(docker, docker_before),
            "committed": False,
            "compose": [path.name for path in root.glob("*compose*")] if root.exists() else [],
            "docker_calls": len(getattr(docker, "calls", []) or []),
        }
    handle = None
    root_fd = None
    document = None
    primary = None
    interrupted = None
    try:
        root_fd = acquire_root_lock(root)
        image = mf.resolve_anchor_image(spec["project"], docker)
        handle = mf.acquire_lock(spec["project"], root, docker, image, lock_owner(mf, root))
        locked = inspect_update_authority(mf, spec, root, docker)
        if locked.get("state") != info.get("state"):
            raise UpdateError("AUTHORITY_CONFLICT", "authority state drifted under the write lock")
        if info.get("state") in ("adopt_legacy", "adopt_schema0"):
            # Inspection invents a fresh deployment_id when no manifest exists.
            # Keep the pre-lock identity so the claim commit stays consistent.
            locked["deployment_id"] = info.get("deployment_id")
        elif locked.get("deployment_id") != info.get("deployment_id"):
            raise UpdateError("AUTHORITY_CONFLICT", "deployment identity drifted under the write lock")
        before_manifest = info.get("manifest") or {}
        after_manifest = locked.get("manifest") or {}
        if before_manifest and after_manifest:
            if before_manifest.get("authority_tx_id") != after_manifest.get("authority_tx_id"):
                raise UpdateError("AUTHORITY_CONFLICT", "authority transaction drifted under the write lock")
            if str(after_manifest.get("challenge_state") or "clean") in mf.WRITE_DISABLED_CHALLENGE_STATES:
                raise UpdateError("WRITE_AUTHORITY_FENCED", "challenge_state drifted under the write lock")
        leftover = residual_names(root, project=spec.get("project"), expected_tx=resume_tx)
        if leftover:
            raise UpdateError("RESIDUAL_FENCE_STATE", leftover[0])
        _run_external_proofs(spec, pg, migrator_connect)
        mf.commit_local_write_authority_adoption(locked, docker)
        locked["expected_tx"] = resume_tx
        locked["resume_tx_id"] = resume_tx
        document = mf.record_update_adoption(locked, docker)
    except UpdateError as exc:
        primary = exc
    except Exception as exc:
        code = getattr(exc, "code", None) or "AUTHORITY_CONFLICT"
        primary = UpdateError(code, str(exc))
        primary.__cause__ = exc
    except BaseException as exc:
        interrupted = exc
    finally:
        release_error = None
        try:
            if handle is not None:
                try:
                    mf.release_lock(handle, docker)
                except BaseException as exc:
                    release_error = exc
        finally:
            if root_fd is not None:
                try:
                    release_root_lock(root_fd)
                except BaseException as exc:
                    if release_error is None:
                        release_error = exc
    if isinstance(release_error, BaseException) and not isinstance(release_error, Exception):
        if interrupted is None:
            interrupted = release_error
        release_error = None
    if interrupted is not None:
        raise interrupted
    if primary is not None:
        raise primary
    if release_error is not None:
        err = UpdateError("LOCK_RELEASE_FAILED", "lock release failed after update adoption committed")
        err.committed = True
        err.document = document
        raise err
    write_locks = observed_lock_acquires(docker, docker_before)
    docker_calls = len(getattr(docker, "calls", []) or [])
    return {
        "committed": True,
        "document": document,
        "write_locks": write_locks,
        "adopted_ops": document.get("adopted_ops"),
        "docker_calls": docker_calls,
        "adoption_docker_calls": document.get("adoption_docker_calls"),
    }

if __name__ == "__main__":
    raise SystemExit(main())
