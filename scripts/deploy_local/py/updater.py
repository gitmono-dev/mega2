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
import tempfile
from contextlib import contextmanager
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
import secrets
import shlex
import socket
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit
import threading
import time
import stat

sys.dont_write_bytecode = True
_SCRIPTS = str(Path(__file__).resolve().parents[2])
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

UPDATE_CHECK_OPEN = True
UPDATE_CLI_OPEN = True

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
    if illegal_skip_pre_backup(args):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "pre-backup bypass is illegal")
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
            return cli_dry_run(argv)
        return cli_update(argv)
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


def _lookup_remote(registry, tag, platform_name=""):
    """Primary remote digest for a tag, or None."""
    primary, _acceptable, _established = _remote_view(registry, tag, platform_name)
    return primary


def _remote_view(registry, tag, platform_name=""):
    """(primary digest, acceptable digests, comparison level established).

    Network evidence is keyed by ``(tag, platform)``. The offline evidence file
    is keyed by tag because it records the platform-independent index digest.
    """
    if not tag or not isinstance(registry, dict):
        return None, [], False
    key = (tag, platform_name or "")
    if key not in registry:
        key = tag
    if key not in registry:
        return None, [], False
    value = registry.get(key)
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
        platform_name = rec.get("platform") or spec.get("platform") or ""
        primary, acceptable, established = _remote_view(registry, rec.get("tag"), platform_name)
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
    """``(directory, named)`` sources of the *current* official template.

    A named directory was given for this purpose, or holds this source tree.
    The install root and the working directory may just as well hold the file
    that was deployed from there.
    """
    roots = []
    for item, named in (
        (os.environ.get("MEGA2_OFFICIAL_COMPOSE_DIR"), True),
        (os.environ.get("MEGA2_COMPOSE_DIR"), True),
        (Path(__file__).resolve().parents[3], True),
        (os.environ.get("MEGA2_INSTALL_ROOT"), False),
        (Path.cwd(), False),
    ):
        if item and Path(item) not in [path for path, _named in roots]:
            roots.append((Path(item), named))
    return roots


def _current_official(spec, authority=None, deploy=None):
    """The current template, or None when only copies of the deployed one exist."""
    mode = _deployment_mode(spec)
    platform_name = spec.get("platform") or _host_platform()
    name = _official_name(mode, platform_name)
    deployed = {Path(item).resolve() for item in (authority, deploy) if item}
    baseline = spec.get("compose_baseline_sha256")
    for root, named in _official_roots():
        path = root / name
        if root.resolve() in deployed or path.resolve().parent in deployed:
            continue
        data = _read_bytes(path)
        if data is None:
            continue
        if not named and hashlib.sha256(data).hexdigest() == baseline:
            # The deployed file itself looks like this. It cannot prove "no drift".
            continue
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
            registry[(tag, platform_name)] = {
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
            code = "BACKUP_CONSISTENCY_UNPROVABLE" if role in business_roles else "CREATE_PRIVILEGE_MISSING"
            raise UpdateError(code, "%s lacks schema CREATE on %s" % (role, db))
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
    controller = getattr(pg, "use_controller", None)
    if callable(controller):
        # An earlier read may have left the export reader or another role selected.
        controller(spec.get("mega2_database"))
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
    admin, _ = resolve_admin_role(spec)
    prove_createrole(pg, admin)
    prove_control_catalog(pg, spec)


def precheck_foundations(spec, root, docker, pg, argv=None, dry_run=False, *,
                         migrator_connect=None, held_lock=None, authority_client=None):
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
    authority = authority_client if authority_client is not None else docker
    info = inspect_update_authority(mf, spec, root, authority)
    _run_external_proofs(spec, pg, migrator_connect)
    precheck_runtime(spec, docker, pg)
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
        if held_lock is None:
            image = mf.resolve_anchor_image(spec["project"], authority)
            handle = mf.acquire_lock(spec["project"], root, authority, image, lock_owner(mf, root))
        else:
            if held_lock.project != spec["project"] or Path(held_lock.authority_root) != root:
                raise UpdateError("LOCK_IDENTITY_MISMATCH", "project lock scope disagrees")
            mf._verify_lock_container(authority, held_lock.cid, held_lock.token, mf.lock_name(spec["project"]))
        locked = inspect_update_authority(mf, spec, root, authority)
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
        precheck_runtime(spec, docker, pg)
        if held_lock is not None:
            mf._verify_lock_container(authority, held_lock.cid, held_lock.token, mf.lock_name(spec["project"]))
        mf.commit_local_write_authority_adoption(locked, authority)
        locked["expected_tx"] = resume_tx
        locked["resume_tx_id"] = resume_tx
        document = mf.record_update_adoption(locked, authority)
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
                    mf.release_lock(handle, authority)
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



def _search_roots(authority, deploy):
    roots = []
    for item in (
        os.environ.get("MEGA2_COMPOSE_DIR"),
        os.environ.get("MEGA2_INSTALL_ROOT"),
        Path.cwd(),
        Path(__file__).resolve().parents[3],
        authority,
        deploy,
    ):
        if not item:
            continue
        path = Path(item)
        if path not in roots:
            roots.append(path)
    return roots


OLD_IMAGE = "sha256:" + ("b" * 64)


CANDIDATE_IMAGE = "sha256:" + ("a" * 64)


CANDIDATE_DIGEST = "a" * 64


FORBIDDEN_CHECK_VERBS = {"tag", "pull", "update", "stop", "start", "rm", "run", "rmi"}


def make_container(name, running=True, restart_policy="unless-stopped", image_id=None, existed=True):
    image_id = image_id or OLD_IMAGE
    return {
        "name": name,
        "id": "cid-" + name,
        "image": "genedna/mega2:" + name,
        "image_id": image_id,
        "old_image_id": image_id,
        "existed": existed,
        "running": running,
        "was_running": running,
        "restart_policy": restart_policy,
        "restart_count": 0,
        "exit_code": 0,
        "started_at": "2026-12-17T00:00:00Z",
        "state": "running" if running else "exited",
        "status": "Up" if running else "Exited",
        "repo": "genedna/mega2",
        "repo_digest": "sha256:" + ("c" * 64),
        "tag": "genedna/mega2:1.4.0",
    }


def base_spec(**overrides):
    official = "services:\n  mega2:\n    image: genedna/mega2:1.4.0\n"
    spec = {
        "project": "mega2",
        "mode": "megaui",
        "tx_id": "tx001",
        "delta": 0,
        "control_role": "mega_admin",
        "managed_roles": ["mega_app"],
        "managed_dbs": ["mega", "megaui"],
        "apply_order": ["mega", "megaui"],
        "unrelated_db": "B",
        "compose_version": "2.29.0",
        "external_admin_urls": {
            "storage-only": "postgresql://mega_admin@db.internal:5432/postgres",
            "megaui": "postgresql://mega_admin@db.internal:5432/postgres",
        },
        "business_dsn": "postgresql://mega_app@db.internal:5432/mega?application_name=app",
        "migrator_dsn": "postgresql://migrator@db.internal:5432/mega?application_name=migrator",
        "external_mega2_migrator_url": None,
        "needs_mega2_migration": False,
        "needs_website_db_init_change": False,
        "evidence": "stamp_match",
        "website_evidence": "stamp_match",
        "dep_dl_07": False,
        "needs_rebind": False,
        "physical_binding": False,
        "bridge_recorded": "172.18.0.2",
        "bridge_live": "172.18.0.2",
        "pg_identity_recorded": "1",
        "pg_identity_live": "1",
        "target_server_address": "10.0.0.8",
        "generation": 3,
        "release_evidence": [{"mega2": "1.4.0", "megaui": "1.4.0"}],
        "registry_kind": "public",
        "repo": "genedna/mega2",
        "old_image_id": OLD_IMAGE,
        "candidate_image_id": CANDIDATE_IMAGE,
        "candidate_digest": CANDIDATE_DIGEST,
        "pg_image": "genedna/postgres@sha256:" + ("d" * 64),
        "pgdata": "mega2-postgres",
        "helper_image": "genedna/website-db-init@sha256:" + ("e" * 64),
        "tables": {"mega": ["items"], "megaui": ["pages"]},
        "sequences": {"mega": ["items_id_seq"], "megaui": ["pages_id_seq"]},
        "official_compose": official,
        "compose_baseline_sha256": hashlib.sha256(official.encode("utf-8")).hexdigest(),
        "local_override": "",
        "migrator_supported": False,
    }
    spec.update(overrides)
    if "services" not in overrides:
        spec["services"] = [make_container("mega2", image_id=spec["old_image_id"])]
    return spec


def open_world(**overrides):
    spec = base_spec(**overrides)
    docker = InMemoryDocker()
    docker.seed(spec)
    pg = InMemoryPg()
    pg.unrelated_db = spec["unrelated_db"]
    for db in spec["managed_dbs"]:
        pg.datacl.setdefault(db, "{mega_app=c/mega_admin}")
    pg.datacl.setdefault(spec["unrelated_db"], "{public=c/postgres}")
    pg.saved_acl = dict(pg.datacl)
    return spec, docker, pg


class InMemoryDocker:
    """In-memory docker double.

    Service containers stay keyed by compose name and answer the three-field
    inspect payload used by later update cards. Authority and lock containers
    speak the Docker CLI JSON that ``manifest.DockerClient`` returns.
    """

    AUTH_LABELS = (
        "com.mega2.deployment_id",
        "com.mega2.authority_root",
        "com.mega2.project",
        "com.mega2.authority_schema",
    )

    def __init__(self):
        self.calls = []
        self.containers = {}
        self.images = set()
        self.tags = {}
        self.latest_mutations = []
        self.help_text = " ".join(HELP_FLAGS) + "\n--pull never\n"
        self.local_ids = {}
        self.help_by_image = {}
        self.compose_version = "2.29.0"
        self.compose_override = True
        self.tag_fail = False
        self.pull_fail = False
        self.volumes = {}
        self.authority = {}
        self.authority_by_id = {}
        self.image_refs = {}
        self._id_counter = 0
        for ref in (
            "nginx:stable-alpine",
            "redis:8.10.1-alpine3.23",
            "postgres:18.7-alpine3.24",
            "genedna/mega2:latest",
        ):
            self.add_image_ref(ref)

    def _next_id(self):
        self._id_counter += 1
        return hashlib.sha256(("inmem-%d" % self._id_counter).encode("utf-8")).hexdigest()

    def add_image_ref(self, ref, image_id=None):
        image_id = image_id or ("sha256:" + hashlib.sha256(str(ref).encode("utf-8")).hexdigest())
        self.image_refs[str(ref)] = image_id
        self.images.add(image_id)
        return image_id

    def seed(self, spec):
        self.project = spec["project"]
        for svc in spec["services"]:
            self.containers[svc["name"]] = json.loads(json.dumps(svc))
            for key in ("image_id", "old_image_id"):
                if svc.get(key):
                    self.images.add(svc[key])
        if spec.get("candidate_image_id"):
            self.images.add(spec["candidate_image_id"])

    def seed_v1_anchors(self, project, deployment_id, authority_root):
        labels = {
            "com.mega2.deployment_id": str(deployment_id),
            "com.mega2.authority_root": str(authority_root),
            "com.mega2.project": str(project),
            "com.mega2.authority_schema": "1",
        }
        vol = "mega2-auth-" + str(project)
        self.volumes[vol] = {"Name": vol, "Labels": dict(labels)}
        cid = self._next_id()
        image = self.image_refs.get("nginx:stable-alpine")
        container = {
            "Id": cid,
            "Name": "/" + vol,
            "Image": image,
            "Config": {"Image": "nginx:stable-alpine", "Labels": dict(labels)},
            "State": {"Running": True},
            "HostConfig": {"RestartPolicy": {"Name": "always"}},
            "Mounts": [{"Type": "volume", "Name": vol, "Destination": _manifest().PIN_MOUNT_TARGET, "RW": False}],
        }
        self.authority[vol] = container
        self.authority_by_id[cid] = container
        return cid

    def has_image(self, image_id):
        return image_id in self.images or image_id in self.image_refs or image_id in self.tags.values()

    def run(self, argv=None, *extra):
        if argv is None:
            parts = list(extra)
        elif isinstance(argv, (list, tuple)):
            parts = list(argv) + list(extra)
        else:
            parts = [argv] + list(extra)
        parts = [str(part) for part in parts]
        self.calls.append(parts)
        return self._dispatch(parts)

    def refresh_containers(self):
        return self.containers

    def _network(self, parts):
        """Docker publishes the bindings of a container while it has a network."""
        network, name = parts[-2:]
        container = self.containers.get(name)
        settings = (container or {}).get("NetworkSettings")
        if settings is None:
            return 1, "", "no such container"
        if parts[1] == "disconnect":
            if settings["Networks"].pop(network, None) is None:
                return 1, "", "container is not connected"
        elif network in settings["Networks"]:
            return 1, "", "endpoint already exists"
        else:
            settings["Networks"][network] = {
                "Aliases": [parts[i + 1] for i, part in enumerate(parts) if part == "--alias"]}
        self._publish(container)
        return 0, "", ""

    @staticmethod
    def _publish(container):
        settings = container.get("NetworkSettings")
        if settings is not None:
            open_now = container.get("running") and settings["Networks"]
            settings["Ports"] = dict((container.get("HostConfig") or {}).get("PortBindings") or {}) if open_now else {}

    def _find_authority(self, ref):
        if ref in self.authority:
            return self.authority[ref]
        if ref in self.authority_by_id:
            return self.authority_by_id[ref]
        for container in self.authority.values():
            if container.get("Id") == ref or str(container.get("Name") or "").lstrip("/") == ref:
                return container
        return None

    def _labels_from_argv(self, parts):
        labels = {}
        for index, item in enumerate(parts):
            if item == "--label" and index + 1 < len(parts):
                key, _, value = parts[index + 1].partition("=")
                labels[key] = value
        return labels

    def _dispatch(self, parts):
        if not parts:
            return 1, "", "empty"
        cmd = parts[0]
        if cmd in ("--help", "help") or "--help" in parts:
            return getattr(self, "help_rc", 0), next((self.help_by_image[x] for x in parts if x in self.help_by_image), self.help_text), ""
        if parts[:2] == ["compose", "version"]:
            return 0, self.compose_version, ""
        if cmd == "compose" and "config" in parts:
            if not self.compose_override:
                return 1, "", "override unsupported"
            return 0, json.dumps({"services": {"probe": {"pull_policy": "never"}}}), ""
        if cmd == "compose" and "up" in parts and "--pull" in parts and parts[parts.index("--pull") + 1] == "never":
            for name in parts[parts.index("--pull") + 2:]:
                tag = next((key for key in self.tags if key.startswith("mega2-rollback/%s/%s:" % (self.project, name))), None)
                if not tag:
                    return 1, "", "missing rollback tag"
                self.containers[name] = make_container(name, running=False, image_id=self.tags[tag])
            return 0, "", ""
        if cmd == "exec" and parts[2:3] == ["pg_isready"]:
            return (0 if self.containers.get(parts[1], {}).get("running") else 1), "", ""
        if parts[:2] == ["image", "ls"]:
            refs = {**self.image_refs, **self.tags}
            if "--format" not in parts:
                return 0, "\n".join(refs), ""
            if "\t" in parts[-1]:
                return 0, "\n".join("%s\t%s\t%s" % (*ref.rsplit(":", 1), iid)
                                    for ref, iid in refs.items() if ":" in ref), ""
            return 0, "\n".join("%s %s" % item for item in refs.items()), ""
        if cmd == "ps":
            if "--filter" in parts:
                label = parts[parts.index("--filter") + 1]
                if label != "label=com.docker.compose.project=" + self.project:
                    return 0, "", ""
                return 0, "\n".join(name for name, svc in self.containers.items() if svc.get("existed", True)), ""
            return 0, "\n".join(name + "\t" + self.project for name, svc in self.containers.items()
                                if svc.get("existed", True)), ""
        if cmd == "network" and parts[1:2] in (["connect"], ["disconnect"]):
            return self._network(parts)
        if parts[:2] == ["volume", "ls"]:
            names = self.volumes
            if "--filter" in parts:
                label = parts[parts.index("--filter") + 1].removeprefix("label=")
                key, _, value = label.partition("=")
                names = [name for name, vol in self.volumes.items() if vol["Labels"].get(key) == value]
            return 0, "\n".join(names), ""
        if cmd == "pull":
            ref = parts[-1]
            if ref.endswith(":latest") or "@sha256:" not in ref:
                self.latest_mutations.append(list(parts))
            if self.pull_fail or "@sha256:" not in ref:
                return 1, "", "pull failed"
            image_id = self.local_ids.setdefault(ref, "sha256:" + ref.split("@sha256:")[-1])
            self.images.add(image_id)
            return 0, image_id, ""
        if cmd == "tag":
            src, dst = parts[1], parts[2]
            if self.tag_fail:
                return 1, "", "tag failed"
            if dst.endswith(":latest") or src.endswith(":latest"):
                self.latest_mutations.append(list(parts))
            image_id = "sha256:" + src.split("@sha256:")[-1] if "@sha256:" in src else src
            self.tags[dst] = image_id
            self.images.add(image_id)
            return 0, "", ""
        if cmd == "update" and len(parts) >= 3 and parts[1].startswith("--restart="):
            name = parts[-1]
            if name not in self.containers:
                return 1, "", "no such container"
            self.containers[name]["restart_policy"] = parts[1].split("=", 1)[1]
            return 0, "", ""
        if cmd == "stop":
            name = parts[-1]
            auth = self._find_authority(name)
            if auth is not None:
                auth["State"]["Running"] = False
                return 0, "", ""
            if name not in self.containers:
                return 1, "", "no such container"
            self.containers[name]["running"] = False
            self.containers[name]["state"] = "exited"
            self.containers[name]["status"] = "Exited"
            self._publish(self.containers[name])
            return 0, "", ""
        if cmd == "start":
            name = parts[-1]
            auth = self._find_authority(name)
            if auth is not None:
                auth["State"]["Running"] = True
                return 0, name, ""
            if name not in self.containers:
                return 1, "", "no such container"
            self.containers[name]["running"] = True
            self.containers[name]["state"] = "running"
            self.containers[name]["status"] = "Up"
            self._publish(self.containers[name])
            return 0, "", ""
        if cmd == "inspect":
            name = parts[-1]
            auth = self._find_authority(name)
            if auth is not None:
                return 0, json.dumps([auth]), ""
            container = self.containers.get(name)
            if container is None:
                return 1, "", "no such container"
            payload = {
                "image_id": container.get("image_id"),
                "running": container["running"] or getattr(self, "inspect_lie", False),
                "restart_policy": container["restart_policy"],
                "status": container["status"],
            }
            return 0, json.dumps(payload), ""
        if cmd == "volume" and len(parts) >= 3 and parts[1] == "inspect":
            volume = self.volumes.get(parts[2])
            if volume is None:
                return 1, "", "no such volume"
            return 0, json.dumps([volume]), ""
        if cmd == "volume" and len(parts) >= 3 and parts[1] == "create":
            name = parts[parts.index("--name") + 1] if "--name" in parts else parts[-1]
            labels = self._labels_from_argv(parts)
            self.volumes[name] = {"Name": name, "Labels": labels}
            return 0, name + "\n", ""
        if cmd == "images":
            refs = list(self.tags) + list(self.image_refs)
            return 0, "\n".join(refs) + ("\n" if refs else ""), ""
        if cmd == "image" and len(parts) >= 3 and parts[1] == "inspect":
            ref = parts[2]
            image_id = self.tags.get(ref, self.local_ids.get(ref, ref))
            if "--format" in parts and image_id in self.images:
                return 0, image_id, ""
            if image_id in self.image_refs:
                resolved = self.image_refs[image_id]
                return 0, json.dumps([{"Id": resolved, "RepoTags": [image_id]}]), ""
            if image_id in self.images or image_id in self.tags.values():
                return 0, json.dumps({"Id": image_id}), ""
            return 1, "", "no such image"
        if cmd == "image" and len(parts) >= 3 and parts[1] == "pull":
            self.add_image_ref(parts[2])
            return 0, "", ""
        if cmd == "rm":
            target = parts[-1]
            auth = self._find_authority(target)
            if auth is not None:
                name = str(auth.get("Name") or "").lstrip("/")
                self.authority.pop(name, None)
                self.authority_by_id.pop(auth.get("Id"), None)
                return 0, target, ""
            self.containers.pop(target, None)
            return 0, "", ""
        if cmd == "rmi":
            self.tags.pop(parts[-1], None)
            return 0, "", ""
        if cmd == "run":
            if "--name" in parts:
                name = parts[parts.index("--name") + 1]
                if name.startswith("mega2-lock-") or name.startswith("mega2-auth-"):
                    cid = self._next_id()
                    image = parts[parts.index("--entrypoint") + 2] if "--entrypoint" in parts else "nginx:stable-alpine"
                    labels = self._labels_from_argv(parts)
                    mounts = []
                    if "--mount" in parts:
                        spec = parts[parts.index("--mount") + 1]
                        fields = dict(item.partition("=")[0:3:2] for item in spec.split(","))
                        if fields.get("type") == "volume":
                            mounts.append({
                                "Type": "volume",
                                "Name": fields.get("source", ""),
                                "Destination": fields.get("target", ""),
                                "RW": fields.get("readonly") not in ("", "true"),
                            })
                    container = {
                        "Id": cid,
                        "Name": "/" + name,
                        "Image": self.image_refs.get(image, image),
                        "Config": {"Image": image, "Labels": labels},
                        "State": {"Running": True},
                        "HostConfig": {"RestartPolicy": {"Name": "always"}},
                        "Mounts": mounts,
                    }
                    self.authority[name] = container
                    self.authority_by_id[cid] = container
                    return 0, cid + "\n", ""
                self.containers.setdefault(name, make_container(name))
            return 0, "", ""
        return 1, "", "unsupported"


def _stored_setting(name, literals):
    """The text PostgreSQL keeps in ``setconfig`` for the literals of one SET."""
    items = [item.replace("''", "'") for item in re.findall(r"'((?:[^']|'')*)'", literals)]
    if name.lower() not in _LIST_SETTINGS:
        if len(items) != 1:
            raise RuntimeError("SET %s takes only one argument" % name)
        return items[0]
    return ", ".join(item if re.fullmatch(r"[a-z_][a-z0-9_$]*", item) else quote_ident(item) for item in items)


class InMemoryPg:
    def __init__(self):
        self.queries = []
        self.rolsuper = False
        self.rolcreaterole = True
        self.signal_backend = True
        self.direct_connect = True
        self.prepared = 0
        self.datacl = {}
        self.db_settings = {}
        self.db_dependencies = {}
        self.role_connlimits = {"mega_app": -1}
        self.schema_table_acl = {}
        self.postgres_acl = "{=c/postgres}"
        self.postgres_acl_writes = 0
        self.postgres_acl_flip = False
        self.sequence_priv = True
        self.create_priv = True
        self.rls_flip = False
        self.rls_drift = None
        self.rls_reads = 0
        self.foreign_roles = False
        self.foreign_sessions = False
        self.b_connect = False
        self.public_connect = False
        self.inherited_connect = False
        self.schema_create = True
        self.dict_rows = False
        self.empty_rows = False
        self.malformed_rows = False
        self.raise_query = None
        self.unreachable = False
        self.role_oids = {"mega_admin": 10, "migrator": 11, "mega_app": 12, "postgres": 1}
        self.revoked = set()
        self.revokes = []
        self.grants = []
        self.connected_roles = ["mega_admin", "migrator"]
        self.writers = ["mega_app"]
        self.terminated = []
        self.host_15433 = True
        self.rustfs_writable = True
        self.db_b_writable = True
        self.unrelated_db = "B"
        self.members = []
        self.superuser_roles = set()
        self.unreachable_hosts = set()
        self.migrator_probes = []
        self.query_database = None
        self.schema_deny = set()
        self.current_role = "mega_admin"
        self.current_db = "postgres"
        self.extra_databases = {}
        self.access_share = []
        self.outbox = [("outbox-row",)]
        self.production_open = False
        self.production_opens = 0
        self.production_restores = 0
        self.saved_acl = {}
        self.sessions = [
            {"usename": role, "datname": db}
            for db in ("mega", "megaui") for role in ("mega_admin", "mega_app")
        ]
        self.query_sessions = []
        self.misroute_databases = set()
        self.db_connlimits = {}
        self.role_settings = {}
        self.schema_acl_by_db = {}
        self.default_acl_by_db = {}
        self.system_identifier = "1"
        self.database_oid = 16384
        self.schema_oid = 2200
        self.server_address = "10.0.0.8"
        self.functiondef = "CREATE FUNCTION mst2_route_scope_valid(text) RETURNS boolean"
        self.catalog_empty = False
        self.b_probes = []
        self.db_owners = {}
        self.schemas = {"mega": ["items"], "megaui": ["pages"]}
        self.table_rows = {"mega": {"items": [[1, "old"]]}, "megaui": {"pages": [[1, "old"]]}}
        self.restored = []
        self.clones = []
        self.catalog_by_db = {"mega": [self._table_row("mega", "items", 101)],
                              "megaui": [self._table_row("megaui", "pages", 102)]}
        self.clone_evidence = {side: dict(seaql_migrations="seaql-v1", queue_control="queue-v1",
                                          qualified_metadata_family="family-v1", website_db_init="website-v1")
                               for side in ("old", "candidate")}

    def _table_row(self, db, name, oid, schema="public", kind="r"):
        return dict(schema=schema, name=name, oid=oid, kind=kind, selectable=True)

    def writer_count(self, databases, roles):
        return sum(role in roles for role in self.writers)

    def wait_ready(self):
        return None

    def leave_isolation(self):
        self.host_15433 = True

    def close_write_barriers(self, docker=None):
        if getattr(self, "fail_close", False):
            raise UpdateError("UPDATE_PRECHECK_FAILED", "write barriers remain open")
        self.host_15433 = False
        self.rustfs_writable = False

    def _acl_roles(self, db):
        return set(_acl_connect_holders(self.datacl.get(db)))

    def _alter(self, sql):
        match = _CONNLIMIT_SQL_RE.fullmatch(sql)
        if match:
            role = _unquote_ident(match.group(1))
            if role not in self.role_oids:
                raise RuntimeError('role "%s" does not exist' % role)
            self.role_connlimits[role] = int(match.group(2))
            return []
        match = _SETTING_SQL_RE.fullmatch(sql)
        if not match:
            raise RuntimeError("syntax error at or near ALTER")
        db_all, role, db_role, reset, name, value = match.groups()
        db = _unquote_ident(db_all or db_role)
        oid = self.role_oids[_unquote_ident(role)] if role else 0
        rows = self.role_settings.setdefault(db, [])
        entry = next((row for row in rows if row["role"] == oid), None)
        if entry is None:
            entry = {"role": oid, "config": []}
            rows.append(entry)
        target = reset or name
        entry["config"] = [item for item in entry["config"] if item.partition("=")[0] != target]
        if name:
            entry["config"].append("%s=%s" % (name, _stored_setting(name, value)))
        if not entry["config"]:
            rows.remove(entry)
        return []

    def _change_connect(self, sql):
        match = _CONNECT_SQL_RE.fullmatch(sql)
        if not match:
            raise RuntimeError("syntax error at or near %s" % sql.split(None, 1)[0])
        verb, option_only, ident, fragment, option = match.groups()
        db = _unquote_ident(ident)
        roles = _split_roles(fragment)
        owner = self.db_owners.get(db, "mega_admin")
        if verb == "REVOKE":
            self.datacl[db] = _acl_revoke(self.datacl.get(db), roles, owner, bool(option_only))
            if not option_only:
                if db != self.unrelated_db:
                    self.revoked.add(db)
                self.revokes.append(db)
            return []
        if getattr(self, "grant_noop", False):
            return []
        self.revoked.discard(db)
        for role in roles:
            self.datacl[db] = _acl_add(self.datacl.get(db), role, owner, bool(option))
        self.grants.append(db)
        return []

    def probe_database_writable(self, db):
        self.b_probes.append(db)
        if not self.can_connect("app", db) or getattr(self, "b_readonly", False):
            raise RuntimeError("cannot execute CREATE TABLE in a read-only transaction")
        return {"database": db, "before": "before", "during": "during",
                "after": getattr(self, "b_after", "before"), "residue": None}

    def outbox_fingerprint(self):
        return _outbox_digest([list(row) for row in self.outbox])

    def dump_database(self, db, path):
        """Write a complete logical dump of one database."""
        if getattr(self, "dump_fail", False):
            raise RuntimeError("pg_dump failed")
        state = {"schema": self.schemas.get(db, []), "rows": self.table_rows.get(db, {})}
        if db == "mega":
            state["outbox"] = [list(row) for row in self.outbox]
        Path(path).write_text(json.dumps(state, sort_keys=True) + "\n", encoding="utf-8")

    def prove_restorable(self, db):
        if getattr(self, "restore_denied", False):
            raise UpdateError("UPDATE_PRECHECK_FAILED", "controller cannot restore %s" % db)
        return [self.db_owners.get(db, "mega_admin")]

    def restore_database(self, db, path, owners=()):
        """Replace the schema and data of one database from its dump."""
        if getattr(self, "restore_fail", False):
            raise RuntimeError("psql restore failed")
        self.restored.append(db)
        self.production_restores += 1
        if getattr(self, "restore_ignored", False):
            return
        state = json.loads(Path(path).read_text(encoding="utf-8"))
        self.schemas[db] = state["schema"]
        self.table_rows[db] = state["rows"]
        if "outbox" in state:
            self.outbox = [tuple(row) for row in state["outbox"]]

    def open_verify_clone(self, spec, docker=None, root=None):
        clone = _MemoryClone(self)
        self.clones.append(clone)
        return clone

    def connect_privilege(self, role, db):
        return self.can_connect(role, db)

    def execute(self, sql, params=None):
        self._apply(sql, params)
        return []

    def query(self, sql, params=None):
        return self._apply(sql, params)

    def can_connect(self, role, db):
        if self.unreachable:
            return False
        if db == self.unrelated_db:
            return self.db_b_writable and db not in self.revoked
        if role in self.connected_roles:
            return True
        if db in self.revoked:
            return False
        return True

    def use_controller(self, database=None):
        self.current_role = "mega_admin"
        self.current_db = database or "postgres"
        self.query_database = None

    def migrator_connect(self, dsn):
        """Read-only factory scoped to the full migrator DSN."""
        self.migrator_probes.append(dsn)
        parsed = parse_pg_dsn(dsn)
        if self.unreachable or parsed["host"] in self.unreachable_hosts:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "external_mega2_migrator_url is unreachable")
        return _MigratorSession(self, parsed)

    def query_in(self, database, sql, params=None):
        previous = self.query_database
        self.query_database = database
        try:
            return self.query(sql, params)
        finally:
            self.query_database = previous

    def _shape(self, rows, keys):
        if self.empty_rows:
            return []
        if self.malformed_rows:
            return [[{}]]
        shaped = []
        for row in rows:
            values = list(row) if isinstance(row, (list, tuple)) else [row]
            if self.dict_rows:
                shaped.append({keys[i]: values[i] for i in range(min(len(keys), len(values)))})
            else:
                shaped.append(values)
        return shaped

    def _apply(self, sql, params):
        params = list(params or [])
        self.queries.append((sql, params))
        database = self.query_database or self.current_db
        self.query_sessions.append((self.current_role, database, sql))
        if self.raise_query is not None:
            raise self.raise_query
        if self.catalog_empty and sql.startswith("SELECT"):
            return []
        if sql == "SELECT current_user, current_database()":
            return [[self.current_role, database]]
        if sql.startswith("SELECT current_database(), count(*) FROM pg_catalog.pg_class"):
            return [[database, len(self.catalog_by_db.get(database, []))]]
        if sql == _pgmod().CURRENT_DATABASE_SQL:
            return [["postgres" if database in self.misroute_databases else database]]
        if sql == _pgmod().MAINTENANCE_ACL_SQL:
            if getattr(self, "catalog_row_override", None):
                return self.catalog_row_override(sql, params)
            name = params[0]
            if name == "postgres":
                acl = self.postgres_acl
                if self.postgres_acl_flip:
                    self.postgres_acl += ",flipped"
                return [[name, acl]]
            if getattr(self, "managed_acl_flip", False) and name in self.datacl:
                self.datacl[name] += ",flipped"
            return [[name, self.datacl[name]]] if name in self.datacl else []
        if sql == _pgmod().PREIMAGE_ROLE_SQL:
            return [[oid, role, role in self.superuser_roles, True, True,
                     role == "mega_admin" and self.rolcreaterole, False, False,
                     self.role_connlimits.get(role, -1), role == "mega_admin" and self.signal_backend]
                    for role, oid in self.role_oids.items()]
        if sql == _pgmod().sm.DB_SQL:
            return [[name, i, "postgres", acl, True, self.db_connlimits.get(name, -1),
                     self.role_settings.get(name, [])]
                    for i, (name, acl) in enumerate({"postgres": self.postgres_acl, **self.datacl}.items(), 1)]
        if sql == _pgmod().sm.ACL_SQL:
            return self.schema_acl_by_db.get(database, [])
        if sql == _pgmod().sm.DEFAULT_ACL_SQL:
            return self.default_acl_by_db.get(database, [])
        if sql == _pgmod().sm.MEMBER_SQL:
            return [dict({"grantor_oid": self.role_oids["postgres"],
                          "direct_inherit": item.get("inherit", True), "direct_set": True,
                          "set_option": True, "admin": False, "inherit": True}, **item)
                    for item in self.members]
        if sql.startswith("SELECT to_regclass"):
            return [[params[0]]]
        if sql.startswith("SELECT oid FROM pg_database"):
            return [[self.database_oid]]
        if sql.startswith("SELECT n.oid AS oid FROM pg_namespace"):
            return [[self.schema_oid]]
        if sql.startswith("SELECT pg_get_functiondef"):
            return [[self.functiondef]]
        if sql.startswith("SELECT inet_server_addr"):
            return [[self.server_address]]
        if "pg_control_system()" in sql:
            return [[self.system_identifier]]
        if "has_database_privilege" in sql and "CONNECT" in sql and len(params) == 2 and isinstance(params[1], list):
            return [[role, self.connect_privilege(role, params[0])] for role in params[1]]
        head = sql.split(None, 1)[0].upper()
        if head == "ALTER":
            return self._alter(sql)
        if head in ("GRANT", "REVOKE"):
            return self._change_connect(sql)
        if head not in ("SELECT", "BEGIN", "ROLLBACK", "COMMIT", "SET", "LOCK"):
            raise RuntimeError('syntax error at or near "%s"' % head)
        if sql == SETTINGS_SQL:
            names = {oid: role for role, oid in self.role_oids.items()}
            return [[names.get(entry["role"], ""), item]
                    for entry in self.role_settings.get(params[0], []) for item in entry["config"]]
        if sql == ROLE_NAMES_SQL:
            return [[oid, role] for role, oid in self.role_oids.items() if oid in params[0]]
        if sql.startswith("SELECT rolname, rolconnlimit"):
            return [[name, self.role_connlimits.get(name, -1)] for name in params[0]]
        if "relkind = 'S'" in sql and "AS selectable" in sql:
            sequence = {"mega": "items_id_seq", "megaui": "pages_id_seq"}.get(database)
            return [dict(schema="public", name=sequence, usage=True, selectable=True)] if sequence else []
        if "AS selectable" in sql and "pg_class" in sql:
            self.rls_reads += 1
            rows = self.catalog_by_db.get(database, [])
            if self.rls_flip and self.rls_reads % 2 == 0:
                return [dict(row, **(self.rls_drift or {"oid": row["oid"] + 1})) for row in rows]
            return rows
        if "pg_terminate_backend" in sql:
            targets = params[1] if len(params) > 1 else self.writers
            databases = params[0] if params and isinstance(params[0], list) else params[:1]
            self.sessions = [
                row for row in self.sessions
                if row["datname"] not in databases or row["usename"] not in targets
            ]
            self.terminated.extend(role for role in self.writers if role in targets)
            self.writers = [role for role in self.writers if role not in targets]
            return []
        if "ACCESS SHARE" in sql or sql.startswith("LOCK TABLE"):
            self.access_share.append(params)
            return []
        if "current_user AS role" in sql:
            return self._shape([[self.current_role, self.query_database or self.current_db]], ["role", "db"])
        if "FROM pg_catalog.pg_database d" in sql and "pg_get_userbyid(d.datdba)" in sql:
            names = ["postgres"] + sorted(set(self.datacl) | set(self.extra_databases))
            rows = []
            for name in names:
                acl = self.datacl.get(name)
                if name == self.unrelated_db and self.b_connect:
                    acl = "{mega_app=c/postgres}"
                owner = self.extra_databases.get(name, "postgres")
                rows.append([name, 1, owner, acl])
            return self._shape(rows, ["db", "db_oid", "owner", "datacl"])
        if "pg_auth_members" in sql and "AS parent" in sql:
            rows = []
            if self.foreign_roles:
                rows.append(["mega_app", "foreign_login", False, True])
            for item in self.members:
                rows.append([
                    item.get("parent"),
                    item.get("member"),
                    bool(item.get("admin")),
                    item.get("inherit", True),
                ])
            return self._shape(rows, ["parent", "member", "admin", "inherit"])
        if "rolsuper AS rolsuper" in sql and "pg_catalog.pg_roles" in sql:
            role = params[0] if params else ""
            if role and role not in self.role_oids and role != "mega_admin":
                return self._shape([], ["rolsuper"])
            flag = bool(self.rolsuper or role in self.superuser_roles)
            return self._shape([[flag]], ["rolsuper"])
        if sql.startswith("SELECT oid AS oid FROM pg_catalog.pg_roles"):
            role = params[0] if params else ""
            oid = self.role_oids.get(role)
            if oid is None:
                return self._shape([], ["oid"])
            return self._shape([[oid]], ["oid"])
        if "rolsuper" in sql:
            return [[self.rolsuper]]
        if "rolcreaterole" in sql:
            role = params[0] if params else ""
            if "pg_catalog.pg_roles" in sql or "pg_roles" in sql:
                if role and role not in self.role_oids and role not in ("mega_admin",):
                    return self._shape([], ["rolcreaterole"])
                return self._shape([[self.rolcreaterole]], ["rolcreaterole"])
            return [[self.rolcreaterole]]
        if "pg_signal_backend" in sql:
            if "pg_catalog" in sql or "AS signal" in sql or self.dict_rows or self.empty_rows or self.malformed_rows:
                return self._shape([[self.signal_backend]], ["signal"])
            return [[self.signal_backend]]
        if "direct_oids" in sql or ("aclexplode" in sql and "CONNECT" in sql):
            db = params[-1] if params else ""
            role = params[0] if params else ""
            role_oid = self.role_oids.get(role, 0)
            public = bool(self.public_connect)
            oids = []
            if self.direct_connect and not self.inherited_connect:
                oids = [self.role_oids.get("mega_admin", 10), self.role_oids.get("migrator", 11)]
                if role_oid and role_oid not in oids:
                    oids.append(role_oid)
            return self._shape([[db, public, oids, role_oid]], ["db", "public_connect", "direct_oids", "role_oid"])
        if "has_schema_privilege" in sql and "CREATE" in sql:
            role = params[0] if params else ""
            denied = (self.query_database, role) in self.schema_deny
            return self._shape([[bool(self.schema_create) and not denied]], ["create_priv"])
        if "has_database_privilege" in sql and "CONNECT" in sql:
            if len(params) == 2:
                return [[self.connect_privilege(*params)]]
            return [[self.direct_connect]]
        if "pg_prepared_xacts" in sql:
            return [[self.prepared]]
        if "has_sequence_privilege" in sql:
            if isinstance(self.sequence_priv, dict):
                return [[self.sequence_priv.get((database, params[-1]), False)]]
            return [[self.sequence_priv]]
        if "has_database_privilege" in sql:
            return [[self.create_priv]]
        if "rls_read" in sql:
            self.rls_reads += 1
            if self.rls_flip and self.rls_reads % 2 == 0:
                return [["off"]]
            return [["on"]]
        if "managed_role_on_foreign" in sql:
            return [[self.foreign_roles]]
        if "pg_auth_members" in sql and "usename" not in sql and "AS parent" not in sql:
            if self.foreign_roles:
                return self._shape([["mega_app", "foreign_login"]], ["role", "member"])
            rows = [[item.get("parent"), item.get("member")] for item in self.members]
            return self._shape(rows, ["role", "member"])
        if "pg_stat_activity" in sql and "usename" in sql and "pg_terminate_backend" not in sql:
            db = params[0] if params else self.unrelated_db
            if self.foreign_sessions:
                return self._shape([["mega_app", db]], ["usename", "datname"])
            return self._shape([], ["usename", "datname"])
        if "pg_db_role_setting" in sql:
            name = params[0] if params else ""
            return [[self.db_settings.get(name, [])]]
        if "pg_shdepend" in sql:
            name = params[0] if params else ""
            rows = [[item] for item in self.db_dependencies.get(name, [])]
            return self._shape(rows, ["role"])
        if "rolconnlimit" in sql:
            return [[dict(self.role_connlimits)]]
        if "relacl" in sql:
            name = params[0] if params else ""
            return [[self.schema_table_acl.get(name, {})]]
        if sql == DEFAULT_DATACL_SQL:
            owner = self.db_owners.get(params[0], "mega_admin")
            return [["{=Tc/%s,%s=CTc/%s}" % (owner, owner, owner)]]
        if "pg_catalog.pg_database" in sql and "datacl" in sql:
            name = params[0] if params else ""
            acl = self.postgres_acl if name == "postgres" else self.datacl.get(name)
            if name == self.unrelated_db and self.b_connect:
                acl = "{mega_app=c/postgres}"
            return self._shape([[name, acl]], ["db", "datacl"])
        if "datacl" in sql:
            name = params[0] if params else ""
            if name == "postgres":
                current = self.postgres_acl
                if self.postgres_acl_flip:
                    self.postgres_acl = current + ",flipped"
                return [[current]]
            return [[self.datacl.get(name)]]
        if sql.startswith("SELECT 1"):
            if self.unreachable:
                return []
            if " AS ok" in sql or self.dict_rows or self.empty_rows or self.malformed_rows:
                return self._shape([[1]], ["ok"])
            return [[1]]
        return []


class _MemoryClone:
    """Double of the isolated clone. Values change only when the candidate runs."""

    def __init__(self, pg):
        self._pg = pg
        self._side = {"mega2": "old", "website": "old"}
        self._outbox = list(pg.outbox)
        self.physical_binding = bool(getattr(pg, "clone_bound", False))
        self.closed = False

    def evidence(self, name):
        service = "website" if name == "website_db_init" else "mega2"
        return self._pg.clone_evidence[self._side[service]].get(name)

    def outbox(self):
        return _outbox_digest([list(row) for row in self._outbox])

    def start_candidate(self):
        if getattr(self._pg, "clone_start_fail", False):
            raise UpdateError("INIT_EVIDENCE_AMBIGUOUS", "candidate did not start on the clone")
        self._side["mega2"] = "candidate"
        self._outbox += list(getattr(self._pg, "clone_outbox_writes", []))

    def run_website_init(self):
        self._side["website"] = "candidate"

    def close(self):
        self.closed = True


def file_snapshot(root):
    root = Path(root)
    found = {}
    if not root.exists():
        return found
    for path in sorted(root.rglob("*")):
        if path.is_file():
            found[str(path.relative_to(root))] = path.read_bytes()
    return found


ROLE_CREATEROLE_SQL = "SELECT rolcreaterole AS rolcreaterole FROM pg_catalog.pg_roles WHERE rolname = %s"


B_DATACL_SQL = "SELECT d.datname AS db, d.datacl AS datacl FROM pg_catalog.pg_database d WHERE d.datname = %s"


B_MEMBER_SQL = (
    "SELECT r.rolname AS role, m.rolname AS member FROM pg_catalog.pg_auth_members am "
    "JOIN pg_catalog.pg_roles r ON r.oid = am.roleid "
    "JOIN pg_catalog.pg_roles m ON m.oid = am.member "
    "WHERE r.rolname = ANY(%s)"
)


class _MigratorSession:
    def __init__(self, adapter, parsed):
        self._adapter = adapter
        self._parsed = parsed

    def query(self, sql, params=None):
        previous_role = getattr(self._adapter, "current_role", None)
        previous_db = getattr(self._adapter, "current_db", None)
        previous_query_db = getattr(self._adapter, "query_database", None)
        if hasattr(self._adapter, "current_role"):
            self._adapter.current_role = self._parsed["user"]
        if hasattr(self._adapter, "current_db"):
            self._adapter.current_db = self._parsed["database"]
        if hasattr(self._adapter, "query_database"):
            self._adapter.query_database = self._parsed["database"]
        try:
            return self._adapter.query(sql, params)
        finally:
            if previous_role is not None:
                self._adapter.current_role = previous_role
            if previous_db is not None:
                self._adapter.current_db = previous_db
            if hasattr(self._adapter, "query_database"):
                self._adapter.query_database = previous_query_db


def prove_createrole(pg, role):
    """Require an affirmative CREATEROLE bit from pg_catalog.pg_roles."""
    if not isinstance(role, str) or not role:
        raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "control role is missing")
    rows = pg_query(pg, ROLE_CREATEROLE_SQL, [role])
    row = require_one_row(rows, "CREATEROLE")
    if require_bool(_cell(row, "rolcreaterole", 0), "rolcreaterole") is not True:
        raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "control role lacks CREATEROLE")
    return True



def _pgmod():
    from deploy_local.py import pg_precheck as pre
    return pre


def _wrap_pg(fn, *args, **kwargs):
    from deploy_local.py.pg_precheck import PgPrecheckError
    try:
        return fn(*args, **kwargs)
    except PgPrecheckError as exc:
        raise UpdateError(exc.code, exc.message) from exc


def precheck_runtime(spec, docker, pg):
    """DL-107 proofs. Callers must run this before adoption and before any revoke."""
    if docker is None or pg is None:
        raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "runtime precheck requires docker and postgresql")
    pre = _pgmod()
    if getattr(pg, "revokes", None):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "ACCESS SHARE cannot follow REVOKE CONNECT")
    databases = _wrap_pg(pre.managed_databases, spec)
    images = _wrap_pg(pre.require_old_images, docker, spec.get("services") or [], spec.get("project") or "mega2")
    version = _wrap_pg(pre.probe_compose, docker)
    _wrap_pg(pre.require_compose, version)
    _wrap_pg(
        pre.require_admin_urls,
        spec.get("external_admin_urls"),
        export_urls=spec.get("external_export_urls"),
    )
    identities = _wrap_pg(pre.prove_connected_identities, pg, spec)
    if not spec.get("business_dsn"):
        raise UpdateError("CREATE_PRIVILEGE_MISSING", "business DSN is absent")
    reads = _wrap_pg(
        pre.read_all_tables,
        pg,
        spec.get("tables") or {},
        managed_dbs=databases,
        role=identities["export"],
    )
    _wrap_pg(
        pre.require_sequences,
        pg,
        spec.get("sequences") or {},
        managed_dbs=databases,
        role=identities["export"],
    )
    _wrap_pg(pre.require_create, pg, databases, spec.get("business_dsn"), spec=spec)
    _wrap_pg(pre.require_rls, pg, databases, role=identities["export"])
    _wrap_pg(pre.require_no_prepared, pg, databases)
    _assert_reads_before_revoke(pg)
    if getattr(pg, "revokes", None):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "read-only precheck issued REVOKE CONNECT")
    preimage = capture_preimage(pg, databases, identities["admin"])
    return {"images": images, "table_reads": reads, "compose_version": version, "preimage": preimage}


def _assert_reads_before_revoke(pg):
    revoke_at = None
    read_at = []
    for index, item in enumerate(getattr(pg, "queries", []) or []):
        sql = item[0] if item else ""
        if "REVOKE CONNECT" in sql and revoke_at is None:
            revoke_at = index
        if "ACCESS SHARE" in sql or "has_sequence_privilege" in sql or "has_schema_privilege" in sql:
            read_at.append(index)
    if revoke_at is not None and any(index > revoke_at for index in read_at):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "a managed read ran after REVOKE CONNECT")



def capture_preimage(pg, databases, role=None):
    return _wrap_pg(_pgmod().capture_acl_preimage, pg, databases, role)



def _acl_entries(acl, owner="mega_admin"):
    items = _normalize_datacl(acl)
    if items is None:
        return [["PUBLIC", "Tc", owner]]
    entries = []
    for item in items:
        role, rest = _acl_grantee(item)
        privs, _, grantor = rest.partition("/")
        entries.append([role, privs, grantor or owner])
    return entries


def _acl_render(entries):
    parts = []
    for role, privs, grantor in entries:
        if role != "PUBLIC" and not re.fullmatch(r"[A-Za-z0-9_]+", role):
            role = '\\"%s\\"' % role.replace('"', '\\"\\"')
            parts.append('"%s=%s/%s"' % (role, privs, grantor))
            continue
        parts.append("%s=%s/%s" % ("" if role == "PUBLIC" else role, privs, grantor))
    return "{" + ",".join(parts) + "}"


def _acl_add(acl, role, grantor="mega_admin", option=False):
    entries = _acl_entries(acl, grantor)
    for entry in entries:
        if entry[0] == role and entry[2] == grantor:
            entry[1] = entry[1].replace("c*", "").replace("c", "") + ("c*" if option or "c*" in entry[1] else "c")
            return _acl_render(entries)
    entries.append([role, "c*" if option else "c", grantor])
    return _acl_render(entries)


def _acl_revoke(acl, roles, grantor="mega_admin", option_only=False):
    kept = []
    for role, privs, given_by in _acl_entries(acl, grantor):
        if role in roles:
            privs = privs.replace("c*", "c") if option_only else privs.replace("c*", "").replace("c", "")
            if not privs:
                continue
        kept.append([role, privs, given_by])
    return _acl_render(kept)




def _unquote_ident(token):
    text = token.strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        return text[1:-1].replace('""', '"')
    return text




def _split_roles(fragment):
    return [_unquote_ident(part) for part in re.findall(r'"(?:[^"]|"")*"|[^,\s]+', fragment)]


_IDENT = r'("(?:[^"]|"")+"|[A-Za-z_][A-Za-z0-9_]*)'
_CONNECT_SQL_RE = re.compile(
    r"(GRANT|REVOKE)( GRANT OPTION FOR)? CONNECT ON DATABASE %s (?:TO|FROM) (.+?)( WITH GRANT OPTION)?" % _IDENT
)
_SETTING_SQL_RE = re.compile(
    r"ALTER (?:DATABASE %s|ROLE %s IN DATABASE %s) (?:RESET ([\w.]+)|SET ([\w.]+) TO ('.*'))" % ((_IDENT,) * 3), re.S
)
_CONNLIMIT_SQL_RE = re.compile(r"ALTER ROLE %s CONNECTION LIMIT (-?\d+)" % _IDENT)






def tag_residue(docker, prefixes=("mega2-rollback/", "mega2-candidate/")):
    if docker is None:
        return []
    return [tag for tag in docker.tags if tag.startswith(prefixes)]


def precheck_createrole(spec, root, pg, dry_run=False):
    manifest = Path(root) / "deployment-manifest.json"
    before = manifest.read_bytes()
    try:
        prove_createrole(pg, spec["control_role"])
    except UpdateError:
        if manifest.read_bytes() != before:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "createrole proof wrote the manifest")
        raise
    if dry_run and manifest.read_bytes() != before:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "dry-run changed the manifest")
    return {"proved": True, "manifest_unchanged": manifest.read_bytes() == before}


def quote_ident(name):
    if not isinstance(name, str) or not name or "\x00" in name:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "invalid SQL identifier")
    return '"' + name.replace('"', '""') + '"'


def fence_path(root):
    return Path(root) / FENCE_NAME


def load_fence(root):
    path = fence_path(root)
    if not path.is_file():
        return None
    return _decode_fence(json.loads(path.read_text(encoding="utf-8")))


def _encode_fence(root, doc):
    """Write service snapshots in the shape that the residual fence scan proves.

    ``manifest.residual_fence_state`` accepts the artifacts of a re-entered
    fence only when each service has a complete, named snapshot.
    """
    encoded = dict(doc)
    encoded.setdefault("authority_root", str(root))
    services = encoded.get("services")
    if isinstance(services, list) and services and all(
        isinstance(item, dict) and item.get("name") for item in services
    ):
        encoded["services"] = {item["name"]: _manifest_snapshot(encoded, item) for item in services}
    return encoded


def _manifest_snapshot(doc, item):
    snap = dict(item)
    snap["service"] = item["name"]
    snap["existed"] = item.get("existed") is not False
    snap["cid"] = item.get("id")
    snap["image_ref"] = item.get("image")
    snap["repo_digests"] = list(item.get("repo_digests") or [])
    snap["rollback_tag"] = "mega2-rollback/%s/%s:%s" % (doc.get("project"), item["name"], doc.get("tx_id"))
    snap["was_running"] = bool(item.get("was_running", item.get("running")))
    for field in _manifest().SNAPSHOT_FIELDS:
        snap.setdefault(field, None)
    return snap


def _decode_fence(doc):
    services = doc.get("services") if isinstance(doc, dict) else None
    if isinstance(services, dict):
        doc["services"] = [dict(snap, name=snap.get("name") or name) for name, snap in services.items()]
    return doc


def _fsync_dir(path):
    fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(fd)
        if hasattr(fcntl, "F_FULLFSYNC"):
            try:
                fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
            except OSError:
                pass
    finally:
        os.close(fd)


def write_fence(root, doc):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    path = fence_path(root)
    payload = json.dumps(_encode_fence(root, doc), separators=(",", ":")).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".update-fence-", suffix=".tmp", dir=str(root))
    tmp = Path(tmp_name)
    try:
        os.write(fd, payload)
        os.fsync(fd)
        if hasattr(fcntl, "F_FULLFSYNC"):
            try:
                fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
            except OSError:
                pass
        os.close(fd)
        fd = None
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        _fsync_dir(root)
    except Exception as exc:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp.unlink()
        except OSError:
            pass
        raise UpdateError("FENCE_PERSIST_FAILED", "cannot persist update fence") from exc
    os.chmod(path, 0o600)
    return path


@contextmanager
def deployment_lock(root):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    lock_path = root / ".lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _json_preimage(preimage):
    settings = {}
    for db, rows in (preimage.get("orig_managed_db_settings") or {}).items():
        if isinstance(rows, list):
            settings[db] = rows
            continue
        packed = []
        for key, value in rows.items():
            if isinstance(key, tuple):
                role, database = key
            else:
                role, database = key, db
            packed.append({"rolname": role, "datname": database, "setconfig": value})
        settings[db] = packed
    relations = {}
    for db, rows in (preimage.get("orig_schema_table_acl") or {}).items():
        if isinstance(rows, list):
            relations[db] = rows
            continue
        packed = []
        for key, value in rows.items():
            if isinstance(key, tuple):
                schema, name = key
            else:
                schema, name = "", key
            packed.append({"nspname": schema, "relname": name, "relacl": value})
        relations[db] = packed
    return {
        "orig_managed_db_acl": dict(preimage.get("orig_managed_db_acl") or {}),
        "orig_managed_db_settings": settings,
        "orig_role_connlimits": dict(preimage.get("orig_role_connlimits") or {}),
        "orig_schema_table_acl": relations,
        "postgres_acl": preimage.get("postgres_acl"),
    }


def _service_snapshot(docker, service):
    name = service["name"]
    live = docker.containers.get(name) or service
    snap = {}
    for field in SERVICE_FIELDS:
        if field in live:
            snap[field] = live[field]
        else:
            snap[field] = service.get(field)
    return snap


def _phase_index(name):
    try:
        return PHASES.index(name)
    except ValueError as exc:
        raise UpdateError("PHASE_REGRESSION", "unknown phase %s" % name) from exc


def advance_phases(names):
    walked = []
    previous = -1
    for name in names:
        index = _phase_index(name)
        if index < previous:
            raise UpdateError("PHASE_REGRESSION", "phase moved backwards")
        previous = index
        walked.append(name)
    return walked


def _require_owner(fence, spec):
    if fence.get("tx_id") != spec.get("tx_id"):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "fence transaction does not match")
    if fence.get("generation") != spec.get("generation"):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "fence generation does not match")
    if fence.get("project") != spec.get("project"):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "fence project does not match")
    if list(fence.get("managed_dbs") or []) != list(spec.get("managed_dbs") or []):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "fence managed databases do not match")
    if list(fence.get("managed_roles") or []) != list(spec.get("managed_roles") or []):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "fence managed roles do not match")


def _complete_preimage(fence, spec):
    acl = fence.get("orig_managed_db_acl")
    if not isinstance(acl, dict):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "ACL preimage is missing")
    for db in spec.get("managed_dbs") or []:
        if db not in acl:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "ACL preimage is incomplete")
    if "orig_role_connlimits" not in fence or "orig_managed_db_settings" not in fence:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "ACL preimage is incomplete")
    return acl


def _live_acl(pg, db):
    """The effective ACL. SQL NULL is expanded to the built-in default."""
    raw = _read_datacl(pg, db)
    if raw in (None, ""):
        rows = pg.query(DEFAULT_DATACL_SQL, [db])
        raw = _catalog_row(rows, 1, "UPDATE_PRECHECK_FAILED", "default ACL row is missing")[0]
    return raw


DEFAULT_DATACL_SQL = (
    "SELECT acldefault('d', d.datdba) AS default_acl FROM pg_catalog.pg_database d WHERE d.datname = %s"
)


def _acl_items(raw):
    """Canonical ACL as ``{(grantee, privileges, grantor)}``.

    PostgreSQL appends a re-granted role at the end of ``datacl``. The order of
    the items carries no meaning, so the comparison ignores it.
    """
    if raw is None or raw == "":
        return None
    if raw == "revoked":
        return frozenset({("revoked", "", "")})
    items = _normalize_datacl(raw)
    if items is None:
        return None
    parsed = set()
    for item in items:
        role, rest = _acl_grantee(item)
        privileges, _, grantor = rest.partition("/")
        parsed.add((role, "".join(sorted(privileges.replace("*", ""))) + "|" + _grant_options(privileges), grantor))
    return frozenset(parsed)


def _acl_grantee(item):
    if item.startswith('"'):
        chars = []
        index = 1
        while index < len(item):
            if item[index] == '"':
                if item[index + 1:index + 2] == '"':
                    chars.append('"')
                    index += 2
                    continue
                break
            chars.append(item[index])
            index += 1
        role = "".join(chars)
        rest = item[index + 1:]
        return role, rest[1:] if rest.startswith("=") else rest
    role, _, rest = item.partition("=")
    return ("PUBLIC" if role in ("", "public") else role), rest


def _grant_options(privileges):
    return "".join(sorted(privileges[i] for i in range(len(privileges) - 1) if privileges[i + 1] == "*"))


def _acl_equal(left, right):
    return _acl_items(left) == _acl_items(right)


def _connect_grants(raw):
    """``{role: grant_option}`` for each grantee that holds CONNECT."""
    grants = {}
    for role, privileges, _grantor in _acl_items(raw) or ():
        held, _, options = privileges.partition("|")
        if "c" in held:
            grants[role] = "c" in options
    return grants


def _role_ident(role):
    return "PUBLIC" if role == "PUBLIC" else quote_ident(role)


def disturb_acl(pg, spec):
    for db in spec.get("managed_dbs") or []:
        pg.datacl[db] = "{worker=c/mega_admin}"


def _owned_compose(root, tx_id):
    root = Path(root)
    found = []
    for name in ("rollback-compose-%s.yml" % tx_id, "candidate-compose-%s.yml" % tx_id):
        path = root / name
        if path.exists():
            found.append(name)
    return found


def _owned_tags(docker, project, tx_id):
    if docker is None:
        return []
    prefixes = (
        "mega2-rollback/%s/" % project,
        "mega2-candidate/%s/" % project,
    )
    return [
        tag
        for tag in docker.tags
        if tag.startswith(prefixes) and tag.endswith(":" + tx_id)
    ]


def _remove_transition_artifacts(root, docker, spec):
    """Remove this transaction's tags and files. The fence stays until they are gone."""
    if docker is not None:
        tags = _refresh_tag_inventory(docker)
        for tag in [tag for tag in tags if _owned_tag(spec, tag)]:
            rc, out, err = docker.run(["rmi", tag])
            if rc != 0:
                raise UpdateError("UPDATE_PRECHECK_FAILED", err or out or "transition tag cleanup failed")
        left = [tag for tag in _refresh_tag_inventory(docker) if _owned_tag(spec, tag)]
        if left:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "transition tag %s remains after removal" % left[0])
    root = Path(root)
    for name in _owned_compose_names(spec) + _owned_work_names(root, spec):
        (root / name).unlink(missing_ok=True)


def _owned_work_names(root, spec):
    """Stage B env files and dumps. They hold credentials and business data."""
    pattern = re.compile(r"stage-b-(?:pg|helper|backup|check)-%s(?:-\d+)?\.(?:env|sql)" % re.escape(str(spec["tx_id"])))
    if not Path(root).is_dir():
        return []
    return sorted(path.name for path in Path(root).iterdir() if pattern.fullmatch(path.name))


def _clear_fence(root):
    path = fence_path(root)
    if path.exists():
        path.unlink()
        _fsync_dir(Path(root))


# A new process cannot measure these again once the update has begun.
RECOVERY_FACTS = ("bridge_recorded", "target_server_address", "needs_rebind", "physical_binding", "dep_dl_07",
                  "pgdata_src", "pgdata_dst")


def _saved_pins(root):
    mf = _manifest()
    return (mf.load_manifest(mf.manifest_path(root)) or {}).get("pinned_images")


def phase_prepared(spec, root, docker, pg=None):
    root = Path(root)
    with deployment_lock(root):
        if fence_path(root).exists():
            raise UpdateError("RESIDUAL_FENCE_STATE", "update fence already exists")
        services = []
        for service in spec.get("services") or []:
            if not service.get("existed", True):
                continue
            services.append(_service_snapshot(docker, service))
        doc = {
            "schema": "mega2.update-fence-state.v1",
            "op": "update",
            "subphase": "prepared",
            "tx_id": spec["tx_id"],
            "generation": spec["generation"],
            "project": spec["project"],
            "managed_dbs": list(spec.get("managed_dbs") or []),
            "managed_roles": list(spec.get("managed_roles") or []),
            "control_role": spec.get("control_role"),
            "unrelated_db": spec.get("unrelated_db"),
            "old_image_id": spec.get("old_image_id"),
            "pg_identity_recorded": spec.get("pg_identity_recorded"),
            "apply_order": list(spec.get("apply_order") or spec.get("managed_dbs") or []),
            "services": services,
            "pre_stop_services": services,
            "acl_revert_intent": False,
            "stop_barrier_started": False,
            "pre_update_pins": _pre_update_pins(spec, _saved_pins(root)),
            **{key: spec.get(key) for key in RECOVERY_FACTS},
        }
        write_fence(root, doc)
        mode = oct(fence_path(root).stat().st_mode & 0o777)
        return {
            "stops": 0,
            "tags": list(docker.tags) if docker is not None else [],
            "mode": mode,
            "fence": True,
        }


def phase_updating_intent(spec, root, docker, pg):
    root = Path(root)
    with deployment_lock(root):
        if not fence_path(root).exists():
            raise UpdateError("UPDATE_PRECHECK_FAILED", "prepared fence is missing")
        fence = load_fence(root)
        _require_owner(fence, spec)
        if fence.get("subphase") != "prepared":
            raise UpdateError("PHASE_REGRESSION", "updating_intent requires prepared")
        before_queries = len(pg.queries)
        preimage = capture_preimage(pg, spec["managed_dbs"])
        # Bind every sampled catalog to the intended database before recording intent.
        for database in spec["managed_dbs"]:
            rows = pg_query_in(pg, database, "SELECT current_database(), count(*) FROM pg_catalog.pg_class", [])
            if len(rows) != 1 or not rows[0] or _cell(rows[0], "current_database", 0) != database:
                raise UpdateError("UPDATE_PRECHECK_FAILED", "catalog database changed before intent")
        packed = _json_preimage(preimage)
        for database, acl in packed["orig_managed_db_acl"].items():
            if acl is None:
                # SQL NULL means the built-in default. REVOKE materializes it, so
                # record the explicit default that a GRANT can restore.
                packed["orig_managed_db_acl"][database] = _live_acl(pg, database)
        fence.update(packed)
        fence["acl_revert_intent"] = True
        fence["stop_barrier_started"] = False
        fence["subphase"] = "updating_intent"
        write_fence(root, fence)
        issued = pg.queries[before_queries:]
        if any("REVOKE CONNECT" in sql for sql, _params in issued):
            raise UpdateError("UPDATE_PRECHECK_FAILED", "intent phase revoked CONNECT")
        return {
            "revokes": [],
            "stops": 0,
            "tags": list(docker.tags) if docker is not None else [],
            "compose": _owned_compose(root, spec["tx_id"]),
        }


def recover_acl(root, pg, spec=None):
    fence = load_fence(root)
    if not fence.get("acl_revert_intent"):
        return {"unrestored": 0, "restored": False}
    if fence.get("subphase") == "fencing_services_and_db":
        return {"unrestored": 0, "restored": False}
    if spec is not None:
        _require_owner(fence, spec)
    preimage = _complete_preimage(fence, spec or {"managed_dbs": list((fence.get("orig_managed_db_acl") or {}))})
    scope = {"managed_dbs": list(preimage), "apply_order": [
        db for db in (fence.get("apply_order") or list(preimage)) if db in preimage
    ]}
    restore_acl_preimage(pg, scope, preimage)
    unrestored = sum(1 for db, expected in preimage.items() if not _acl_equal(_live_acl(pg, db), expected))
    postgres = fence.get("postgres_acl")
    if postgres is not None and not _acl_equal(_live_acl(pg, "postgres"), postgres):
        unrestored += 1
    if unrestored:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "managed ACL preimage was not restored")
    return {"unrestored": unrestored, "restored": True}


def _restore_services(docker, fence):
    mismatches = 0
    for snap in fence.get("services") or []:
        name = snap["name"]
        live = docker.containers.get(name)
        if live is None:
            mismatches += 1
            continue
        docker.run(["update", "--restart=%s" % snap["restart_policy"], name])
        if snap.get("running"):
            docker.run(["start", name])
        elif live.get("running"):
            docker.run(["stop", name])
        live = docker.containers.get(name) or {}
        if live.get("restart_policy") != snap.get("restart_policy") or bool(live.get("running")) != bool(snap.get("running")):
            mismatches += 1
    return mismatches


def reenter_update(spec, root, docker, pg):
    """Disk-driven re-entry for prepared and updating_intent crashes."""
    root = Path(root)
    with deployment_lock(root):
        if not fence_path(root).exists():
            return {"fence": False, "stops": 0, "tags": [], "compose": [], "intent": 0}
        fence = load_fence(root)
        _require_owner(fence, spec)
        phase = fence.get("subphase")
        if phase not in ("prepared", "updating_intent"):
            raise UpdateError("UPDATE_PRECHECK_FAILED", "re-entry is only defined before fencing completes")
        if phase == "updating_intent" and fence.get("acl_revert_intent"):
            recover_acl(root, pg, spec)
        if phase == "updating_intent" and fence.get("stop_barrier_started"):
            restore_sql_route(spec, fence, docker, pg)
            if _restore_services(docker, fence):
                raise UpdateError("UPDATE_PRECHECK_FAILED", "services were not restored after the interrupted update")
        _remove_transition_artifacts(root, docker, spec)
        _clear_fence(root)
        tags = _owned_tags(docker, spec["project"], spec["tx_id"])
        compose = _owned_compose(root, spec["tx_id"])
        return {
            "fence": fence_path(root).exists(),
            "stops": 0,
            "tags": tags,
            "compose": compose,
            "intent": 0,
            "host_15433": pg.host_15433 if pg is not None else True,
            "rustfs_writable": pg.rustfs_writable if pg is not None else True,
        }


def _inspect_stopped(docker, name):
    rc, out, err = docker.run(["inspect", name])
    if rc != 0 or not out:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "inspect failed for %s" % name)
    payload = json.loads(out)
    if payload.get("running") or payload.get("restart_policy") != "no" or payload.get("status") not in ("Exited", "exited"):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "three-field inspect failed for %s" % name)
    return payload


def _migrator_roles(spec):
    """Roles of the configured migrator DSNs. Deployments choose these names."""
    users = [dsn_user(spec[key]) for key in ("migrator_dsn", "external_mega2_migrator_url") if spec.get(key)]
    return [user for user in dict.fromkeys(users) if user]


def _validate_scope(spec):
    roles = list(spec.get("managed_roles") or [])
    dbs = list(spec.get("managed_dbs") or [])
    if not roles or not dbs:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "managed terminate scope is empty")
    control = set(_migrator_roles(spec)) | {spec.get("control_role")}
    if set(roles) & control:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "managed roles overlap control roles")


def phase_fencing(spec, root, docker, pg):
    root = Path(root)
    events = []
    with deployment_lock(root):
        if not fence_path(root).exists():
            raise UpdateError("UPDATE_PRECHECK_FAILED", "fencing requires a persisted intent fence")
        fence = load_fence(root)
        _require_owner(fence, spec)
        if fence.get("subphase") != "updating_intent":
            raise UpdateError("PHASE_REGRESSION", "fencing requires updating_intent")
        if not fence.get("acl_revert_intent"):
            raise UpdateError("UPDATE_PRECHECK_FAILED", "acl_revert_intent is not persisted")
        _complete_preimage(fence, spec)
        _validate_scope(spec)
        for db in spec.get("apply_order") or spec["managed_dbs"]:
            roles = ", ".join(["PUBLIC"] + [quote_ident(role) for role in spec["managed_roles"]])
            sql = "REVOKE CONNECT ON DATABASE %s FROM %s" % (quote_ident(db), roles)
            pg.execute(sql)
            events.append("revoke")
            for role in spec["managed_roles"]:
                rows = pg.query(
                    "SELECT has_database_privilege(%s, %s, 'CONNECT')",
                    [role, db],
                )
                if rows and rows[0][0]:
                    raise UpdateError("UPDATE_PRECHECK_FAILED", "managed role still has CONNECT")
            control_rows = pg.query(
                "SELECT has_database_privilege(%s, %s, 'CONNECT')",
                [spec["control_role"], db],
            )
            if not control_rows or not control_rows[0][0]:
                raise UpdateError("UPDATE_PRECHECK_FAILED", "control role lost CONNECT")
        fence["stop_barrier_started"] = True
        fence["subphase"] = "updating_intent"
        write_fence(root, fence)
        for service in spec.get("services") or []:
            if not service.get("existed", True) or service["name"] == spec.get("sql_service"):
                # The bundled PostgreSQL keeps running for the drain and the
                # backup. It leaves its networks before the marker is written.
                continue
            name = service["name"]
            docker.run(["update", "--restart=no", name])
            docker.run(["stop", name])
            events.append("stop")
            _inspect_stopped(docker, name)
            events.append("inspect")
        pg.query(
            "SELECT pg_terminate_backend(pid) FROM pg_catalog.pg_stat_activity "
            "WHERE datname = ANY(%s) AND pid <> pg_backend_pid() AND usename = ANY(%s)",
            [list(spec["managed_dbs"]), list(spec["managed_roles"])],
        )
        events.append("terminate")
        try:
            recheck_prepared(pg, spec["managed_dbs"])
        except UpdateError as refused:
            try:
                recover_acl(root, pg, spec)
                if _restore_services(docker, fence):
                    raise UpdateError("UPDATE_PRECHECK_FAILED", "failed to restore services after drain")
            except UpdateError as undo:
                # The refusal code stays primary. The fence remains for re-entry.
                raise UpdateError(refused.code, "%s; undo is incomplete: %s" % (refused.message, undo.message)) from undo
            raise
        events.append("recheck")
        writers = pg.writer_count(spec["managed_dbs"], spec["managed_roles"])
        if writers:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "managed writers remain")
        isolate_sql_service(spec, root, docker, fence)
        pg.close_write_barriers(docker)
        events.append("close")
        if pg.host_15433 or pg.rustfs_writable:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "write barriers are still open")
        if not pg.can_connect(spec["control_role"], spec["managed_dbs"][0]):
            raise UpdateError("UPDATE_PRECHECK_FAILED", "control role disconnected")
        prove_database_b_writable(pg, spec)
        fence = load_fence(root)
        fence["outbox_fingerprint"] = pg.outbox_fingerprint()
        fence["subphase"] = "fencing_services_and_db"
        fence["stop_barrier_started"] = True
        write_fence(root, fence)
        events.append("marker")
        published = load_fence(root)
        if published.get("subphase") != "fencing_services_and_db":
            raise UpdateError("UPDATE_PRECHECK_FAILED", "fencing marker was not published")
        if pg.host_15433 or pg.rustfs_writable:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "write barrier opened after the marker")
        return {
            "events": events,
            "writers": writers,
            "production_restores": pg.production_restores,
            "fencing_recorded": True,
        }



EVIDENCE_CLASSES = ("seaql_migrations", "queue_control", "qualified_metadata_family")


HELP_FLAGS = ("--database-url-fd", "--target-server-address", "--target-server-port", "--expected-identity-json", "--mode")


def recheck_prepared(pg, databases):
    rows = pg.query(
        "SELECT count(*) FROM pg_catalog.pg_prepared_xacts WHERE database = ANY(%s)",
        [list(databases)],
    )
    if not rows:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "pg_prepared_xacts catalog row is missing")
    count = int(rows[0][0])
    if count != 0:
        raise UpdateError("EXTERNAL_PG_PREPARED_XACTS_PRESENT", "pg_prepared_xacts count is %s" % count)
    return 0


def _clone_value(clone, side, name):
    value = clone.evidence(name)
    if value in (None, ""):
        raise UpdateError("INIT_EVIDENCE_AMBIGUOUS", "missing %s evidence on %s clone" % (name, side))
    return value


def verify_clone(pg, spec, docker=None, root=None):
    """Run the candidate on an isolated copy and compare evidence before and after.

    Production is only read. The clone is removed on every path.
    """
    has_website = spec.get("mode") == "megaui"
    clone = pg.open_verify_clone(spec, docker, root)
    try:
        bound = bool(clone.physical_binding)
        if bound:
            # A server with a physical identity binding cannot start on a copy.
            return {"physical_binding": True, "has_website_db_init": has_website}
        old = {name: _clone_value(clone, "old", name) for name in EVIDENCE_CLASSES}
        website = {"old": _clone_value(clone, "old", "website_db_init")} if has_website else None
        outbox = clone.outbox()
        if has_website:
            clone.run_website_init()
            website["candidate"] = _clone_value(clone, "candidate", "website_db_init")
        clone.start_candidate()
        candidate = {name: _clone_value(clone, "candidate", name) for name in EVIDENCE_CLASSES}
        if clone.outbox() != outbox:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "verify-clone outbox changed")
    finally:
        clone.close()
    return {
        "physical_binding": False,
        "needs_mega2_migration": any(old[name] != candidate[name] for name in EVIDENCE_CLASSES),
        "needs_website_db_init_change": bool(website) and website["old"] != website["candidate"],
        "evidence": {"old": old, "candidate": candidate, "website": website},
        "has_website_db_init": has_website,
    }


def classify_row(spec):
    has_website = spec.get("mode") == "megaui"
    needs_mega2 = bool(spec.get("needs_mega2_migration"))
    needs_website = bool(spec.get("needs_website_db_init_change")) if has_website else False
    if not needs_mega2 and not needs_website:
        return {"row": 2 if has_website else 1, "bypass_stage_b": True, "restore_entries": data_restore_entries(spec)}
    row = 4 if has_website else 3
    if needs_mega2:
        url = spec.get("external_mega2_migrator_url")
        if not spec.get("migrator_supported") or not url:
            raise UpdateError(
                "MEGA2_STANDALONE_MIGRATE_UNSUPPORTED",
                "mega2 migration needs both standalone migrate support and external_mega2_migrator_url",
            )
    return {"row": row, "bypass_stage_b": False}


def _probe_image(docker, image_id):
    if not image_id:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "help probe image id is missing")
    argv = [
        "run",
        "--rm",
        "--network",
        "none",
        "--entrypoint",
        "mega2",
        image_id,
        "service",
        "rebind-storage-identity",
        "--help",
    ]
    rc, out, err = docker.run(argv)
    text = out or ""
    flags = {flag: flag in text for flag in HELP_FLAGS}
    supported = rc == 0 and all(flags.values())
    return {
        "image_id": image_id,
        "argv": argv,
        "rc": rc,
        "supported": supported,
        "flags": flags,
        "target_server_address": flags["--target-server-address"],
        "network_none": "--network" in argv and "none" in argv,
    }


def pull_candidates(spec, docker, root=None):
    from deploy_local.py import download_pull as dp
    results = []
    services = [svc for svc in spec.get("services") or [] if svc.get("existed", True)]
    if not services:
        services = [{"name": "mega2", "repo": spec.get("repo"), "candidate_digest": spec.get("candidate_digest")}]
    try:
        for service in services:
            if service.get("candidate_keep_current"):
                continue
            repo = service.get("repo") or spec.get("repo")
            digest = service.get("candidate_digest") or spec.get("candidate_digest")
            pulled = dp.pull_candidate(
                docker,
                repo=repo,
                digest=digest,
                project=spec["project"],
                service=service["name"],
                tx_id=spec["tx_id"],
            )
            measured = service.get("candidate_image_id")
            if measured and pulled["image_id"] != measured:
                raise _drifted("stage_a")
            results.append(pulled)
    except dp.PullError as exc:
        raise UpdateError(exc.code, exc.message) from exc
    return {"results": results, "latest_mutations": []}


def _record_probe_on_fence(root, spec, probe, pulled):
    fence = load_fence(root)
    _require_owner(fence, spec)
    fence["help_probe"] = probe
    fence["candidate_images"] = {item["service"]: item["image_id"] for item in pulled["results"]}
    write_fence(root, fence)
    return fence


def run_stage_a(spec, root, docker, pg):
    if spec.get("physical_binding") and not spec.get("dep_dl_07"):
        raise UpdateError("MEGA2_IDENTITY_REBIND_UNSUPPORTED", "physical binding without DEP-DL-07")
    root = Path(root)
    with deployment_lock(root):
        if fence_path(root).exists():
            raise UpdateError("RESIDUAL_FENCE_STATE", "unfinished update fence is present")
    try:
        pulled, probe, measured, decided, row = _measure_candidate(spec, root, docker, pg)
    except BaseException:
        # No fence exists yet, so a candidate tag left here would have no owner.
        _remove_transition_artifacts(root, docker, spec)
        raise
    prepared = phase_prepared(spec, root, docker, pg)
    with deployment_lock(root):
        _record_probe_on_fence(root, spec, probe, pulled)
    rebind = rebind_precheck(decided, docker, root, pg)
    if rebind["code"] != "OK":
        # Nothing is stopped, revoked or tagged for rollback yet.
        reenter_update(spec, root, docker, pg)
        raise UpdateError(rebind["code"], "positive rebind remains deferred")
    rollback = arm_rollback(spec, root, docker)
    intent = phase_updating_intent(spec, root, docker, pg)
    fencing = phase_fencing(spec, root, docker, pg)
    fence = load_fence(root)
    if fence.get("help_probe") != probe:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "help probe was not frozen on the fence")
    fence["clone_evidence"] = measured["evidence"]
    write_fence(root, fence)
    return {
        "prepared": prepared,
        "rollback": rollback,
        "rebind": rebind,
        "intent": intent,
        "fencing": fencing,
        "pull": pulled,
        "help_probe": probe,
        "evidence": measured,
        "row": row,
        "spec": decided,
    }


def _measure_candidate(spec, root, docker, pg):
    """Pull, probe and measure the candidate. Production is only read."""
    pulled = pull_candidates(spec, docker, root)
    if not pulled["results"]:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "candidate pre-pull returned no image")
    old_id = spec.get("old_image_id") or (spec.get("services") or [{}])[0].get("image_id")
    candidate_id = _mega2_candidate(spec, {item["service"]: item["image_id"] for item in pulled["results"]})
    probe = {
        "old": _probe_image(docker, old_id),
        "candidate": _probe_image(docker, candidate_id),
    }
    if probe["old"]["image_id"] != old_id or probe["candidate"]["image_id"] != candidate_id:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "help probe image id was not bound")
    if spec.get("needs_rebind") and not (probe["old"]["supported"] and probe["candidate"]["supported"]):
        # Only a rebind uses this command. Images without it can still be updated.
        raise UpdateError("MEGA2_IDENTITY_REBIND_UNSUPPORTED", "dual image help probe failed")
    measured = verify_clone(pg, spec, docker, root)
    if measured["physical_binding"]:
        if not spec.get("dep_dl_07"):
            raise UpdateError("MEGA2_IDENTITY_REBIND_UNSUPPORTED", "physical binding without DEP-DL-07")
        raise UpdateError("DEFER-DL-04", "positive rebind remains deferred")
    decided = dict(spec)
    decided.pop("evidence", None)
    decided.pop("website_evidence", None)
    decided["needs_mega2_migration"] = measured["needs_mega2_migration"]
    decided["needs_website_db_init_change"] = measured["needs_website_db_init_change"]
    return pulled, probe, measured, decided, classify_row(decided)



def _catalog_value(row):
    if isinstance(row, dict):
        for key in ("rolsuper", "rolcreaterole", "ok", "signal"):
            if key in row:
                return row[key]
        return next(iter(row.values()), None)
    if isinstance(row, (list, tuple)):
        return row[0] if row else None
    return row


def _foundation_catalog(spec, pg):
    if getattr(pg, "raise_query", None):
        raise pg.raise_query
    role = spec["control_role"]
    rows = pg.query(ROLE_CREATEROLE_SQL, [role])
    if not rows or _catalog_value(rows[0]) is not True:
        raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "control role lacks CREATEROLE")
    rows = pg.query("SELECT rolsuper FROM pg_catalog.pg_roles WHERE rolname = %s", [role])
    if getattr(pg, "empty_rows", False) or not rows:
        raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "role catalog row is missing")
    if getattr(pg, "malformed_rows", False) or _catalog_value(rows[0]) is True:
        if getattr(pg, "malformed_rows", False) or _catalog_value(rows[0]) is not False and _catalog_value(rows[0]) is not True:
            if getattr(pg, "malformed_rows", False):
                raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "role catalog row is malformed")
        if _catalog_value(rows[0]) is True:
            raise UpdateError("CONTROL_ROLE_IS_SUPERUSER", "control role must not be superuser")
    rows = pg.query("SELECT pg_has_role(%s, 'pg_signal_backend', 'USAGE')", [role])
    if not rows or _catalog_value(rows[0]) is not True or not getattr(pg, "signal_backend", True):
        raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "control role lacks pg_signal_backend")
    if getattr(pg, "public_connect", False) or getattr(pg, "inherited_connect", False) or not getattr(pg, "direct_connect", True):
        raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "control role lacks direct CONNECT")
    for db in spec.get("managed_dbs") or []:
        rows = pg.query("SELECT has_database_privilege(%s, %s, 'CONNECT')", [role, db])
        if not rows or _catalog_value(rows[0]) is not True:
            raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "control role lacks direct CONNECT on %s" % db)
    if getattr(pg, "schema_create", True) is False:
        raise UpdateError("BACKUP_CONSISTENCY_UNPROVABLE", "control role lacks schema CREATE")
    member_params = [list(spec.get("managed_roles") or [])]
    rows = pg.query(
        "SELECT member FROM pg_catalog.pg_auth_members WHERE member = ANY(%s)",
        member_params,
    )
    if getattr(pg, "foreign_roles", False) or (rows and _catalog_value(rows[0])):
        raise UpdateError("MANAGED_ROLE_ON_FOREIGN_DB", "managed role landed on unrelated database B")
    rows = pg.query(
        "SELECT datname FROM pg_catalog.pg_stat_activity WHERE datname = %s",
        [spec.get("unrelated_db")],
    )
    if getattr(pg, "foreign_sessions", False) or getattr(pg, "b_connect", False):
        raise UpdateError("MANAGED_ROLE_ON_FOREIGN_DB", "managed role has a session on database B")
    return True


class _ReadonlyDocker:
    """Run read-only probes without appending to the adoption call list."""

    def __init__(self, inner):
        self._inner = inner

    def run(self, argv=None, *extra):
        if hasattr(self._inner, "run_readonly"):
            return self._inner.run_readonly(argv, *extra)
        return self._inner.run(argv, *extra)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _format_acl(roles, owner="mega_admin"):
    parts = []
    for role in sorted(role for role in roles if role != "PUBLIC"):
        parts.append("%s=c/%s" % (role, owner))
    if "PUBLIC" in roles:
        parts.append("=c/%s" % owner)
    return "{%s}" % ",".join(parts)


def _sql_role(sql, marker):
    if marker not in sql:
        return None
    tail = sql.split(marker, 1)[1].strip().strip(";")
    tail = tail.strip('"').split()[0].strip('"')
    if tail == "PUBLIC":
        return "PUBLIC"
    return tail or None


def atomic_write(path, text, mode=0o600):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.with_name("%s.%s.%s.tmp" % (path.name, os.getpid(), secrets.token_hex(4)))
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        os.write(fd, text.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(tmp, mode)
    os.replace(tmp, path)
    dirfd = os.open(str(path.parent), os.O_RDONLY)
    try:
        os.fsync(dirfd)
    finally:
        os.close(dirfd)


def snapshot_service(container):
    return {field: container.get(field) for field in SERVICE_FIELDS}


def new_fence(spec, docker=None):
    services = []
    source = spec.get("services") or []
    if docker is not None:
        source = []
        for svc in spec.get("services") or []:
            live = docker.containers.get(svc["name"], svc)
            source.append(live)
    for svc in spec.get("services") or []:
        live = docker.containers.get(svc["name"], svc) if docker is not None else svc
        services.append(snapshot_service(live))
    return {
        "schema": "mega2.update-fence-state.v1",
        "op": "update",
        "subphase": "prepared",
        "tx_id": spec.get("tx_id"),
        "project": spec.get("project"),
        "generation": spec.get("generation"),
        "managed_dbs": list(spec.get("managed_dbs") or []),
        "services": services,
        "pre_stop_services": [snapshot_service(svc) for svc in (spec.get("services") or [])],
        "acl_revert_intent": False,
        "stop_barrier_started": False,
        "orig_managed_db_acl": {},
        "help_probe": {},
        "old_image_id": spec.get("old_image_id"),
    }


def stop_count(docker):
    return sum(1 for call in docker.calls if call and call[0] == "stop")


def _require_predecessor(root, spec, expected):
    if not fence_path(root).is_file():
        raise UpdateError("UPDATE_PRECHECK_FAILED", "predecessor fence is missing")
    doc = load_fence(root)
    if doc.get("tx_id") != spec.get("tx_id") or doc.get("project") != spec.get("project"):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "fence transaction does not match")
    if doc.get("subphase") != expected:
        raise UpdateError("PHASE_REGRESSION", doc.get("subphase") or "")
    return doc


def _sample_catalog(pg, spec):
    if getattr(pg, "catalog_empty", False):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "catalog evidence is empty")
    acls = {}
    for db in spec.get("managed_dbs") or []:
        pg.query("SELECT datname, datacl FROM pg_catalog.pg_database WHERE datname = %s", [db])
        pg.query("SELECT relname, relacl FROM pg_catalog.pg_class WHERE relkind = 'r'", [db])
        acls[db] = pg.datacl.get(db)
        if not acls[db]:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "managed ACL row is missing")
    again = {db: pg.datacl.get(db) for db in acls}
    if again != acls or getattr(pg, "managed_acl_flip", False):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "managed ACL changed while sampling")
    return acls


def preimage_inconsistencies(root, docker):
    doc = load_fence(root)
    snapshot = doc.get("pre_stop_services") or []
    bad = 0
    for row in snapshot:
        if isinstance(row, dict):
            row = [row.get(key) for key in SERVICE_FIELDS]
        if not isinstance(row, (list, tuple)) or not row:
            continue
        name = row[0]
        live = docker.containers.get(name)
        if live is None:
            bad += 1
            continue
        if bool(live.get("running")) != bool(row[SERVICE_FIELDS.index("running")]):
            bad += 1
    return bad


def _scoped_terminate(pg, spec):
    roles = [role for role in (spec.get("managed_roles") or []) if role not in {spec.get("control_role"), *_migrator_roles(spec)}]
    if not roles:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "terminate scope is empty")
    for db in spec.get("managed_dbs") or []:
        pg.query(
            "SELECT pg_terminate_backend(pid) FROM pg_catalog.pg_stat_activity WHERE datname = %s AND usename = ANY(%s)",
            [db, roles],
        )
    return roles


DRAIN_ATTEMPTS = 10


def _drain_managed(pg, spec):
    """End every managed session and prove that no managed writer is left."""
    for attempt in range(DRAIN_ATTEMPTS):
        if attempt:
            time.sleep(READY_PAUSE / 5)
        roles = _scoped_terminate(pg, spec)
        writers = pg.writer_count(spec["managed_dbs"], roles)
        if not writers:
            return 0
    raise UpdateError("UPDATE_PRECHECK_FAILED", "managed writers remain")


def needs_from_evidence(value):
    if value == "stamp_drift":
        return True
    if value in ("absent", "stamp_match"):
        return False
    raise UpdateError("INIT_EVIDENCE_AMBIGUOUS", "clone evidence is not a known class")


def apply_evidence(spec):
    updated = dict(spec)
    if "evidence" not in spec or "website_evidence" not in spec:
        raise UpdateError("INIT_EVIDENCE_AMBIGUOUS", "verify-clone evidence is missing")
    updated["needs_mega2_migration"] = needs_from_evidence(spec.get("evidence"))
    if spec.get("mode") == "megaui":
        updated["needs_website_db_init_change"] = needs_from_evidence(spec.get("website_evidence"))
    else:
        updated["needs_website_db_init_change"] = False
    return updated


def data_restore_entries(spec):
    return [] if not spec.get("delta") else ["mega2"]


def _service_image_id(service):
    image_id = service.get("image_id")
    old = service.get("old_image_id")
    if not isinstance(image_id, str) or not image_id.startswith("sha256:"):
        raise UpdateError("ROLLBACK_IMAGE_MISSING", "service %s has no frozen image_id" % service.get("name"))
    if old and old != image_id:
        raise UpdateError("ROLLBACK_IMAGE_MISSING", "service %s image_id conflicts with old_image_id" % service.get("name"))
    return image_id


def arm_rollback(spec, root, docker):
    events = []
    lines = ["services:"]
    tags = []
    for service in spec.get("services") or []:
        if service.get("existed", True) is False:
            continue
        image_id = _service_image_id(service)
        tag = "mega2-rollback/%s/%s:%s" % (spec.get("project"), service["name"], spec.get("tx_id"))
        rc, _out, err = docker.run(["tag", image_id, tag])
        if rc != 0:
            raise UpdateError("ROLLBACK_IMAGE_MISSING", err or "tag failed")
        tags.append(tag)
        lines.append("  %s:" % service["name"])
        lines.append("    image: %s" % tag)
        lines.append("    pull_policy: never")
    events.append("tag")
    path = Path(root) / ("rollback-compose-%s.yml" % spec.get("tx_id"))
    atomic_write(path, "\n".join(lines) + "\n")
    events.append("compose")
    return {"events": events, "compose": str(path), "rollback_tag": tags[0] if tags else "", "tags": tags}


def record_help_probe(docker, root, spec=None):
    old = (spec or {}).get("old_image_id") or OLD_IMAGE
    candidate = (spec or {}).get("candidate_image_id") or CANDIDATE_IMAGE
    probe = {"old": _probe_image(docker, old), "candidate": _probe_image(docker, candidate)}
    if fence_path(root).is_file():
        doc = load_fence(root)
    else:
        doc = {"schema": "mega2.update-fence-state.v1", "subphase": "prepared", "tx_id": (spec or {}).get("tx_id"), "services": [list(SERVICE_FIELDS)]}
    doc["help_probe"] = probe
    write_fence(root, doc)
    return probe


def _probe_capable(entry, image_id=None):
    """One frozen probe proves the rebind only when it is complete and bound."""
    if not isinstance(entry, dict) or not isinstance(entry.get("flags"), dict):
        return False
    probed = entry.get("image_id")
    if not isinstance(probed, str) or not probed.startswith("sha256:") or (image_id and probed != image_id):
        return False
    return (type(entry.get("rc")) is int and entry["rc"] == 0 and entry.get("supported") is True
            and entry.get("target_server_address") is True
            and all(entry["flags"].get(flag) is True for flag in HELP_FLAGS))


def _mega2_candidate(spec, images=None):
    service = next((svc for svc in spec.get("services") or [] if svc.get("name") == "mega2"), {})
    return (images or {}).get("mega2") or service.get("candidate_image_id") or spec.get("candidate_image_id")


def _probe_images(spec, fence):
    """The images that the two frozen probes must have run."""
    fence = fence or {}
    return {"old": fence.get("old_image_id") or spec.get("old_image_id"),
            "candidate": _mega2_candidate(spec, fence.get("candidate_images"))}


def gc06_stub(probe, requested, expected, images=None):
    if not isinstance(requested, str) or not requested or not isinstance(expected, str) or not expected:
        raise UpdateError("GC06_UNSUPPORTED", "rebind target address is absent")
    if not _capabilities_from_fence(probe, images):
        raise UpdateError("GC06_UNSUPPORTED", "two complete rebind probes of the recorded images are required")
    if requested != expected:
        raise UpdateError("GC06_TARGET_MISMATCH", "requested target does not match the recorded target")
    return True


def sql_catalog_oracle(recorded, live=None, *, pg=None, expected=None):
    if pg is not None:
        observed = read_system_identifier(pg)
        if live is not None and str(observed) != str(live):
            raise UpdateError("PG_IDENTITY_METADATA_MISMATCH", "system identifier changed")
        live = observed
        catalog = {}
        if expected or _has_metadata_namespace(pg):
            catalog = read_sql_catalog(pg)
        if any(catalog.get(k) != value for k, value in (expected or {}).items()):
            raise UpdateError("PG_IDENTITY_METADATA_MISMATCH", "catalog oracle drifted")
    if recorded is None or live is None or str(recorded) != str(live):
        raise UpdateError("PG_IDENTITY_METADATA_MISMATCH", "system identifier mismatch")
    return True


def _capabilities_from_fence(probe, images=None):
    probe = probe if isinstance(probe, dict) else {}
    return all(_probe_capable(probe.get(side), (images or {}).get(side)) for side in ("old", "candidate"))


def rebind_precheck(spec, docker, root, pg):
    if spec.get("physical_binding") and not spec.get("dep_dl_07"):
        raise UpdateError("MEGA2_IDENTITY_REBIND_UNSUPPORTED", "physical binding without DEP-DL-07")
    before = len(docker.calls)
    if not fence_path(root).is_file():
        raise UpdateError("UPDATE_PRECHECK_FAILED", "help probe fence is missing")
    doc = load_fence(root)
    probe = doc.get("help_probe")
    if not isinstance(probe, dict) or "old" not in probe or "candidate" not in probe:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "fence help probe is missing")
    code = "OK"
    if spec.get("needs_rebind"):
        images = _probe_images(spec, doc)
        if not _capabilities_from_fence(probe, images):
            raise UpdateError("MEGA2_IDENTITY_REBIND_UNSUPPORTED", "recorded images cannot rebind")
        requested = spec.get("requested_target") or spec.get("target_server_address")
        expected = spec.get("target_server_address")
        gc06_stub(probe, requested, expected, images)
        code = "DEFER-DL-04"
    else:
        sql_catalog_oracle(spec.get("pg_identity_recorded"), pg=pg)
    return {
        "code": code,
        "new_calls": len(docker.calls) - before,
        "capabilities": probe,
        "stops": 0,
        "acl_changes": 0,
        "fence_writes": 0,
    }


def same_gen_restore_applies(fence):
    return bool(fence.get("stop_barrier_started")) and fence.get("subphase") in ("fencing_services_and_db", "stage_b_mutating", "updating_intent")


def recovery_snapshot(fence):
    return {
        "old_image_id": fence.get("old_image_id"),
        "services": fence.get("services"),
        "pre_stop_services": fence.get("pre_stop_services") or fence.get("services"),
        "orig_managed_db_acl": fence.get("orig_managed_db_acl") or {},
    }


def _read_datacl(pg, db):
    rows = pg.query("SELECT datname, datacl FROM pg_catalog.pg_database WHERE datname = %s", [db])
    if len(rows) != 1 or len(rows[0]) != 2 or rows[0][0] != db:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "missing ACL catalog evidence")
    return rows[0][1]


# The backup is back, but the CONNECT grants may be only partly restored.
RESTORE_COMPLETE = "restore_complete"


def _return_access(spec, root, pg, doc):
    """The last rollback step in the databases. It never touches data."""
    restore_acl_preimage(pg, spec, doc.get("orig_managed_db_acl") or {})
    prove_database_b_writable(pg, spec)
    doc["subphase"] = "cleared"
    write_fence(root, doc)


def rollback_stage_b(spec, root, docker, pg):
    doc = load_fence(root)
    if not doc or doc.get("subphase") not in ("stage_b_mutating", RESTORE_COMPLETE):
        return {"ran": False, "steps": []}
    if not _fence_owned(spec, doc) or doc.get("generation") != spec["generation"]:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "stale rollback identity")
    if set(doc.get("orig_managed_db_acl") or {}) != set(spec["managed_dbs"]):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "ACL preimage is incomplete")
    if doc["subphase"] == RESTORE_COMPLETE:
        # Clients may have written since the first grant. The data is final.
        _return_access(spec, root, pg, doc)
        return {"ran": True, "images": {}, "generation": spec["generation"], "data": None,
                "steps": ["restore_acl", "clear_phase"]}
    # An interrupted stop barrier restores the same generation without
    # attempting the deferred positive rebind. Physical recovery still needs proof.
    helpers = doc.get("stage_b_helpers") or []
    if any(not _owned_helper_name(spec, name) for name in helpers):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "foreign rollback helper")
    _start_sql_service(spec, docker, pg, helpers)
    recovery = spec
    if doc.get("stop_barrier_started") and not spec.get("physical_binding"):
        recovery = dict(spec, needs_rebind=False)
    gate = _rollback_rebind_gate(recovery, docker, root, pg)
    recheck_prepared(pg, spec["managed_dbs"])
    images = {}
    for svc in spec["services"]:
        if not svc.get("existed", True):
            continue
        old = _service_old_image(spec, svc, doc)
        if not old or not docker.has_image(old):
            raise UpdateError("ROLLBACK_IMAGE_MISSING", _repo_digest_guidance(spec, svc))
        images[svc["name"]] = old
    if not images:
        raise UpdateError("ROLLBACK_IMAGE_MISSING", "no rollback inventory")
    before = len(docker.calls)
    apply_external_stage_b_lock(pg, spec)
    recheck_prepared(pg, spec["managed_dbs"])
    _remove_stage_b_helpers(docker, helpers)
    if gate["recover"]:
        _publish_cold_pgdata(spec, docker, root, pg)
    for name, old in images.items():
        tag = "mega2-rollback/%s/%s:%s" % (spec["project"], name, spec["tx_id"])
        rc, _, err = docker.run(["tag", old, tag])
        if rc:
            raise UpdateError("ROLLBACK_IMAGE_MISSING", err or "rollback tag failed")
    _refuse_own_latest(docker, before)
    compose = _ensure_rollback_compose(spec, root, docker, doc)
    recreate = getattr(docker, "recreate_service", None)
    if callable(recreate):
        # The rollback Compose file pins images only. Creating a service from it
        # would drop the environment, mounts and ports of the deployment.
        for name, old in images.items():
            if name != spec.get("sql_service"):
                recreate(name, old, "no", False)
    else:
        rc, _, err = docker.run(["compose", "-p", spec["project"], "-f", str(compose),
                                 "up", "--no-start", "--pull", "never", *images])
        if rc:
            raise UpdateError("UPDATE_PRECHECK_FAILED", err or "rollback compose failed")
    for name, old in images.items():
        rc, out, _ = docker.run(["inspect", name])
        payload = json.loads(out) if not rc else {}
        if isinstance(payload, list):
            payload = payload[0] if payload else {}
        if (payload.get("image_id") or payload.get("Image")) != old:
            raise UpdateError("ROLLBACK_IMAGE_MISSING", "rollback readback disagrees")
    data = restore_same_generation_backup(pg, spec, doc, root)
    restore_database_preimage(pg, spec, doc)
    _drain_managed(pg, spec)
    # From the first grant on, a client can commit new rows. This phase must be
    # durable before that, so that no re-entry restores the backup again.
    doc["subphase"] = RESTORE_COMPLETE
    write_fence(root, doc)
    _return_access(spec, root, pg, doc)
    return {"ran": True, "images": images, "generation": spec["generation"], "data": data,
            "steps": ["block_connections", "remove_helpers", "restore_images", "restore_acl", "clear_phase"]}


def _pre_stop_record(doc, service):
    for snap in (doc or {}).get("pre_stop_services") or []:
        if isinstance(snap, dict) and snap.get("name") == service["name"]:
            return snap
    return service


def rollback_refusal(spec, root, docker, pg):
    """Undo an update that stopped before Stage B wrote any data."""
    doc = load_fence(root) or {}
    if doc and not _fence_owned(spec, doc):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "foreign update fence")
    preimage = doc.get("orig_managed_db_acl") or {}
    if preimage and not doc.get("acl_revert_intent"):
        doc["acl_revert_intent"] = True
        write_fence(root, doc)
    if doc.get("acl_revert_intent") or preimage:
        restore_acl_preimage(pg, spec, preimage)
    restore_sql_route(spec, doc, docker, pg)
    for service in spec.get("services") or []:
        if service.get("existed", True) is False:
            continue
        name = service["name"]
        if name not in docker.containers:
            continue
        # After a crash the live container is already stopped. The fence knows its old state.
        recorded = _pre_stop_record(doc, service)
        policy = recorded.get("restart_policy") or "unless-stopped"
        rc, _out, err = docker.run(["update", "--restart=%s" % policy, name])
        if rc != 0:
            raise UpdateError("UPDATE_PRECHECK_FAILED", err or "restart policy restore failed")
        if recorded.get("was_running", recorded.get("running", True)):
            rc, _out, err = docker.run(["start", name])
            if rc != 0:
                raise UpdateError("UPDATE_PRECHECK_FAILED", err or "start failed")
    _remove_transition_artifacts(root, docker, spec)
    _clear_fence(root)
    return {"fence": fence_path(root).exists(), "transition": transition_residue(root, docker, spec),
            "datacl": {db: _live_acl(pg, db) for db in spec["managed_dbs"]}}



def _pullmod():
    from deploy_local.py import download_pull as pull
    return pull


def _compose():
    from deploy_local.py import compose_gen as cg
    return cg


def _sync_update_manifest(mf, path, document, dir_sync=None):
    try:
        return getattr(mf, "sync_manifest_durable")(path, document, dir_sync=dir_sync)
    except Exception as exc:
        if exc.__class__.__name__ == "ManifestSyncError":
            raise
        if getattr(exc, "code", "") == "MANIFEST_DIR_SYNC_PENDING":
            raise mf.ManifestSyncError("MANIFEST_SYNC_PENDING", str(exc)) from exc
        raise


def _catalog_row(rows, width, code, message):
    if not rows or not rows[0] or len(rows[0]) < width:
        raise UpdateError(code, message)
    return rows[0]


def _image_tags(docker):
    rc, out, err = docker.run(["image", "ls"])
    if rc != 0:
        raise UpdateError("UPDATE_PRECHECK_FAILED", err or "image ls failed")
    return {line.strip() for line in (out or "").splitlines() if line.strip()}


def read_system_identifier(pg):
    rows = pg.query("SELECT system_identifier FROM pg_catalog.pg_control_system()")
    row = _catalog_row(rows, 1, "UPDATE_PRECHECK_FAILED", "pg_control_system catalog row is missing")
    if row[0] is None or str(row[0]) == "":
        raise UpdateError("UPDATE_PRECHECK_FAILED", "pg_control_system catalog row is malformed")
    return str(row[0])


def _quiet(docker, pg, root, before_services, before_revokes, before_fence, before_acl):
    if list(pg.revokes) != before_revokes or pg.datacl != before_acl:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "rebind precheck mutated state")
    if stop_count(docker) != 0:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "rebind precheck stopped a service")
    if _service_snapshot(docker) != before_services:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "rebind precheck changed a service")
    now = fence_path(root).read_bytes() if fence_path(root).exists() else None
    if now != before_fence:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "rebind precheck wrote the fence")


def restore_acl_preimage(pg, spec, preimage):
    """Restore the recorded CONNECT grants with GRANT and REVOKE, then re-read them."""
    if set(preimage) != set(spec["managed_dbs"]):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "ACL preimage is incomplete")
    restored = {}
    for db in reversed(spec.get("apply_order") or spec["managed_dbs"]):
        if preimage[db] in (None, "", "revoked"):
            raise UpdateError("UPDATE_PRECHECK_FAILED", "ACL preimage is incomplete")
        target = _connect_grants(preimage[db])
        current = _connect_grants(_live_acl(pg, db))
        ident = quote_ident(db)
        for role in sorted(role for role in current if role not in target):
            pg.execute("REVOKE CONNECT ON DATABASE %s FROM %s" % (ident, _role_ident(role)), [db])
        for role in sorted(role for role in current if current[role] and target.get(role) is False):
            pg.execute("REVOKE GRANT OPTION FOR CONNECT ON DATABASE %s FROM %s" % (ident, _role_ident(role)), [db])
        for role in sorted(role for role in target if current.get(role) is None or target[role] and not current[role]):
            sql = "GRANT CONNECT ON DATABASE %s TO %s" % (ident, _role_ident(role))
            pg.execute(sql + (" WITH GRANT OPTION" if target[role] else ""), [db])
        restored[db] = _live_acl(pg, db)
        if not _acl_equal(restored[db], preimage[db]):
            raise UpdateError("UPDATE_PRECHECK_FAILED", "ACL readback failed for %s" % db)
    return restored


def dsn_with_options(dsn, options):
    parts = urlsplit(dsn)
    query = parse_qsl(parts.query, keep_blank_values=True)
    prior = [value for key, value in query if key == "options"]
    query = [(key, value) for key, value in query if key != "options"]
    query.append(("options", " ".join(prior + [options])))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query, quote_via=quote), parts.fragment))


def rewrite_dsn_host(dsn, hostport):
    parts = urlsplit(str(dsn))
    userinfo, sep, _host = parts.netloc.rpartition("@")
    netloc = ("%s@%s" % (userinfo, hostport)) if sep else hostport
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def _require_database(dsn, database, label):
    """A migration must reach its own database, never the one of another service."""
    parts = urlsplit(dsn)
    # Session options of the operator are merged later. They do not name a target.
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if key != "options"]
    plain = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query, quote_via=quote), ""))
    if parse_pg_dsn(plain)["database"] != (database or parse_pg_dsn(plain)["database"]):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "%s must target database %s" % (label, database))
    return dsn


def helper_env(spec):
    """Build Stage B helper env. Builtin DSNs point at the isolated loopback.

    The website, the engine and the administrator each keep their own login and
    database. Only then is the host rewritten.
    """
    builtin = (spec.get("pg_topology") or "builtin") == "builtin"
    shape = "megaui" if spec.get("mode") == "megaui" else "storage-only"
    needs_mega2 = bool(spec.get("needs_mega2_migration"))
    needs_website = bool(spec.get("needs_website_db_init_change"))
    writable = [] if builtin else ["-c default_transaction_read_only=off"]

    def target(dsn, options):
        if builtin:
            dsn = rewrite_dsn_host(dsn, "127.0.0.1:5432")
        return dsn_with_options(dsn, " ".join(options)) if options else dsn

    env = {}
    if needs_website:
        website = spec.get("migrator_dsn")
        if not website:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "migrator DSN is missing")
        _require_database(website, spec.get("megaui_database"), "website migrator URL")
        env["DATABASE_URL"] = target(website, writable)
    if needs_mega2:
        engine = spec.get("external_mega2_migrator_url")
        owner = spec.get("mega2_schema_owner")
        if not engine or (owner and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", owner)):
            raise UpdateError("UPDATE_PRECHECK_FAILED", "engine migrator URL and schema owner are required")
        _require_database(engine, spec.get("mega2_database"), "engine migrator URL")
        env["MEGA_DATABASE__DB_URL"] = target(engine, writable + (["-c role=" + owner] if owner else []))
    if needs_mega2 or needs_website:
        # The argv-safe URLs carry no password. The helper gets the full one
        # through its private env file.
        admin = spec.get("helper_admin_dsn") or spec["external_admin_urls"][shape]
        if admin_dsn_sets_role(admin):
            raise UpdateError("UPDATE_PRECHECK_FAILED", "admin DSN cannot set role")
        env["DATABASE_ADMIN_URL"] = target(admin, writable)
    if "PGOPTIONS" in env:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "global PGOPTIONS is not permitted")
    return env


def published_port_count(argv_lists):
    flags = {"-p", "--publish", "--publish-all", "-P"}
    return sum(1 for argv in argv_lists for part in argv if part in flags)


def _write_env_file(path, mapping):
    path = Path(path)
    lines = []
    for key in sorted(mapping):
        value = str(mapping[key])
        if "\n" in value or "\r" in value or "=" in str(key):
            raise UpdateError("UPDATE_PRECHECK_FAILED", "helper env value is not a single line")
        lines.append("%s=%s" % (key, value))
    atomic_write(path, "\n".join(lines) + ("\n" if lines else ""), 0o600)
    return path


def external_lock_held(pg, spec):
    managed = list(spec.get("managed_dbs") or [])
    roles = list(spec.get("managed_roles") or [])
    if not managed or not roles:
        return False
    revoked = getattr(pg, "revoked", set())
    if spec.get("unrelated_db") in revoked:
        return False
    for db in managed:
        if db not in revoked:
            return False
        if any(pg.can_connect(role, db) for role in roles):
            return False
    return True


def _stage_b_commands(spec):
    commands = []
    if spec.get("needs_website_db_init_change"):
        commands.append(("website", spec["helper_image"], list(spec.get("website_init_command") or [])))
    if spec.get("needs_mega2_migration"):
        commands.append(("mega", spec.get("mega2_image") or spec["candidate_image_id"], ["service", "migrate"]))
    return commands


READY_PAUSE = 0.5


def _wait_stage_b_pg(docker, name, attempts=60):
    for _ in range(attempts):
        rc, out, err = docker.run(["inspect", name])
        if rc == 0:
            try:
                payload = json.loads(out)
            except (TypeError, ValueError):
                payload = {}
            if payload.get("running") is True:
                ready, _ready_out, _ready_err = docker.run(
                    ["exec", name, "pg_isready", "-h", "127.0.0.1", "-p", "5432"]
                )
                if ready == 0:
                    return True
        time.sleep(READY_PAUSE)
    raise UpdateError("UPDATE_PRECHECK_FAILED", "stage B postgres did not become ready")


def _host_loopback(dsn):
    parts = urlsplit(str(dsn or ""))
    return (parts.hostname or "") in ("127.0.0.1", "localhost", "::1")


def _container_dsn(dsn, *, host_network=False):
    """A host loopback address is not reachable from a helper container."""
    if host_network or not _host_loopback(dsn):
        return dsn
    parts = urlsplit(dsn)
    return rewrite_dsn_host(dsn, "host.docker.internal:%d" % (parts.port or 5432))


def _sql_endpoints(docker, name):
    """Networks of the bundled PostgreSQL service, with what a reconnect needs."""
    data = docker.containers.get(name) or {}
    short = str(data.get("Id") or "")[:12]
    found = {}
    for network, entry in ((data.get("NetworkSettings") or {}).get("Networks") or {}).items():
        entry = entry or {}
        ipam = entry.get("IPAMConfig") or {}
        found[network] = {
            "aliases": [alias for alias in entry.get("Aliases") or [] if alias and alias != short],
            "ipv4": ipam.get("IPv4Address") or None, "ipv6": ipam.get("IPv6Address") or None,
            "links": list(entry.get("Links") or []),
        }
    return found


def published_endpoints(docker):
    """Host ports that Docker forwards to this project right now."""
    found = []
    for name, data in sorted(docker.refresh_containers().items()):
        for port, bindings in ((data.get("NetworkSettings") or {}).get("Ports") or {}).items():
            found += ["%s:%s->%s" % (name, item.get("HostPort"), port) for item in bindings or []]
    return found


def isolate_sql_service(spec, root, docker, fence):
    """Take the bundled PostgreSQL off every network. Its host port closes with that.

    The server keeps running on its own PGDATA. Only ``docker exec`` reaches it
    until :func:`restore_sql_route` reconnects the recorded networks.
    """
    name = spec.get("sql_service")
    if not name:
        return
    endpoints = _sql_endpoints(docker, name)
    if not endpoints or {"host", "none"} & set(endpoints):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "PostgreSQL service %s has no network that can be closed" % name)
    fence["sql_networks"] = endpoints
    write_fence(root, fence)
    rc, out, err = docker.run(["update", "--restart=no", name])
    if rc != 0:
        raise UpdateError("UPDATE_PRECHECK_FAILED", err or out or "PostgreSQL restart policy was not changed")
    for network in endpoints:
        rc, out, err = docker.run(["network", "disconnect", network, name])
        if rc != 0:
            raise UpdateError("UPDATE_PRECHECK_FAILED", err or out or "PostgreSQL service was not isolated")


def restore_sql_route(spec, fence, docker, pg):
    """Give the bundled PostgreSQL its networks and its host port back. Repeatable."""
    name = spec.get("sql_service")
    saved = (fence or {}).get("sql_networks")
    if not name or not saved:
        return
    docker.refresh_containers()
    live = _sql_endpoints(docker, name)
    for network, entry in saved.items():
        if network in live:
            continue
        argv = ["network", "connect"]
        if network != "bridge":
            for alias in entry.get("aliases") or []:
                argv += ["--alias", alias]
        for key, flag in (("ipv4", "--ip"), ("ipv6", "--ip6")):
            if entry.get(key):
                argv += [flag, entry[key]]
        for link in entry.get("links") or []:
            argv += ["--link", link]
        rc, out, err = docker.run(argv + [network, name])
        if rc != 0:
            raise UpdateError("UPDATE_PRECHECK_FAILED", err or out or "PostgreSQL service was not reconnected")
    docker.refresh_containers()
    if set(_sql_endpoints(docker, name)) != set(saved):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "PostgreSQL networks were not restored")
    rc, out, err = docker.run(["start", name])
    if rc != 0:
        raise UpdateError("UPDATE_PRECHECK_FAILED", err or out or "PostgreSQL service did not start")
    pg.leave_isolation()


def _stop_sql_service(spec, docker):
    """Two servers must never open one PGDATA, so the service stops first."""
    name = spec.get("sql_service")
    if not name:
        return
    for argv in (["update", "--restart=no", name], ["stop", name]):
        rc, out, err = docker.run(argv)
        if rc != 0:
            raise UpdateError("UPDATE_PRECHECK_FAILED", err or out or "PostgreSQL service did not stop")
    _inspect_stopped(docker, name)


def _start_sql_service(spec, docker, pg, helpers):
    """Remove the helper server, then return PGDATA to the PostgreSQL service."""
    name = spec.get("sql_service")
    if not name:
        return
    _remove_stage_b_helpers(docker, helpers)
    rc, out, err = docker.run(["start", name])
    if rc != 0:
        raise UpdateError("UPDATE_PRECHECK_FAILED", err or out or "PostgreSQL service did not start")
    if pg is not None:
        pg.wait_ready()


def enter_stage_b(spec, root, docker, pg):
    needs_m = bool(spec.get("needs_mega2_migration"))
    needs_w = bool(spec.get("needs_website_db_init_change"))
    needs = needs_m or needs_w
    env = helper_env(spec) if needs else {}
    doc = load_fence(root) or new_fence(spec)
    events = []
    if not needs:
        if doc.get("subphase") == "stage_b_mutating":
            raise UpdateError("PHASE_REGRESSION", "stage_b_mutating persisted without a migration need")
        return {
            "persisted": False,
            "violation": 0,
            "plan": None,
            "env": env,
            "events": events,
            "host_ports": 0,
            "lock_held": external_lock_held(pg, spec),
        }
    external = spec.get("pg_topology") == "external"
    if external and not external_lock_held(pg, spec):
        doc["orig_managed_db_acl"] = _writes_open_preimage(spec, root, pg)
        if fence_path(root).is_file():
            write_fence(root, doc)
        apply_external_stage_b_lock(pg, spec)
        events.append("lock")
    if not external_lock_held(pg, spec):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "external write lock is missing before Stage B")
    root = Path(root)
    if not external and not spec.get("pgdata"):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "installed PGDATA is not known")
    loopback_dsn = next((value for value in env.values() if _host_loopback(value)), None)
    use_host_net = (
        external
        and isinstance(pg, _CliPg)
        and loopback_dsn is not None
        and pg._use_host_network(loopback_dsn)
    )
    if external:
        env = {key: _container_dsn(value, host_network=use_host_net) for key, value in env.items()}
    pg_env = {
        "POSTGRES_PASSWORD": spec.get("stage_b_pg_password") or "stage-b",
        "POSTGRES_HOST_AUTH_METHOD": "scram-sha-256",
        "POSTGRES_USER": "postgres",
    }
    if spec.get("pgdata_dir"):
        pg_env["PGDATA"] = spec["pgdata_dir"]
    pg_env_file = _write_env_file(root / ("stage-b-pg-%s.env" % spec["tx_id"]), pg_env)
    helper_env_file = _write_env_file(root / ("stage-b-helper-%s.env" % spec["tx_id"]), env)
    commands = _stage_b_commands(spec)
    plan = _compose().stage_b_helper_plan(
        spec["project"],
        spec["tx_id"],
        spec.get("pg_image"),
        commands[0][1],
        env,
        pgdata=spec.get("pgdata"),
        pgdata_target=spec.get("pgdata_target") or "/var/lib/postgresql/data",
        pg_env_file=pg_env_file,
        helper_env_file=helper_env_file,
        topology=spec.get("pg_topology") or "builtin",
        helper_commands=commands,
        external_network="host" if use_host_net else "bridge",
    )
    if plan.get("connect") != ("external" if external else "127.0.0.1:5432"):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "builtin helper connect target is not loopback")
    for key, value in env.items():
        if external:
            continue
        if "127.0.0.1:5432" not in str(value):
            raise UpdateError("UPDATE_PRECHECK_FAILED", "%s does not target 127.0.0.1:5432" % key)
        if "db.internal" in str(value):
            raise UpdateError("UPDATE_PRECHECK_FAILED", "%s still targets db.internal" % key)
    missing = 0
    if needs_w and "DATABASE_URL" not in env:
        missing += 1
    if "DATABASE_ADMIN_URL" not in env:
        missing += 1
    if needs_m and "MEGA_DATABASE__DB_URL" not in env:
        missing += 1
    if missing:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "required Stage B env is missing")
    doc["stage_b_backup"] = capture_stage_b_backup(spec, root, pg)
    events.append("backup")
    doc["subphase"] = "stage_b_mutating"
    doc["stage_b_helpers"] = list(plan["names"])
    doc["old_image_id"] = spec.get("old_image_id")
    doc["website_db_init_completed"] = False
    write_fence(root, doc)
    events.append("register")
    live = load_fence(root) or {}
    if live.get("stage_b_helpers") != list(plan["names"]) or live.get("subphase") != "stage_b_mutating":
        raise UpdateError("UPDATE_PRECHECK_FAILED", "stage_b_helpers were not persisted before launch")
    grants_before = list(getattr(pg, "grants", []))
    open_ports = []

    def observe_ports():
        # Measured on the engine, not read from the helper arguments.
        open_ports.extend(published_endpoints(docker))
        if open_ports:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "Stage B has a published port: %s" % open_ports[0])

    try:
        observe_ports()
        if not external:
            _stop_sql_service(spec, docker)
            rc, out, err = docker.run(plan["pg_argv"])
            if rc != 0:
                raise UpdateError("UPDATE_PRECHECK_FAILED", err or out or "stage B postgres helper failed")
            _wait_stage_b_pg(docker, plan["pg_name"])
            observe_ports()
        for argv in plan["helper_argvs"]:
            rc, out, err = docker.run(argv)
            if rc != 0:
                raise UpdateError("UPDATE_PRECHECK_FAILED", "stage B migrator helper failed with status %s: %s" % (
                    rc, (err or out or "no output").strip()[-600:]))
        _start_sql_service(spec, docker, pg, plan["names"])
        observe_ports()
        events.append("run")
    except Exception:
        failed = load_fence(root) or doc
        failed["website_db_init_completed"] = False
        write_fence(root, failed)
        raise
    if list(getattr(pg, "grants", [])) != grants_before:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "Stage B unlocked the external write lock")
    if not external_lock_held(pg, spec):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "external write lock was not held through Stage B")
    doc = load_fence(root) or doc
    doc["website_db_init_completed"] = True
    write_fence(root, doc)
    argv_lists = ([] if external else [plan["pg_argv"]]) + list(plan["helper_argvs"])
    return {
        "persisted": True,
        "violation": 0,
        "plan": plan,
        "env": env,
        "events": events,
        "host_ports": published_port_count(argv_lists) + len(open_ports),
        "lock_held": external_lock_held(pg, spec),
        "website_db_init_completed": True,
        "missing_injections": 0,
        "fence": load_fence(root),
        "commands": commands,
    }


def stage_b_persistence(spec, root):
    """Persist ``stage_b_mutating`` only when a migration flag is set."""
    needs_m = bool(spec.get("needs_mega2_migration"))
    needs_w = bool(spec.get("needs_website_db_init_change"))
    doc = load_fence(root) or new_fence(spec)
    if needs_m or needs_w:
        doc["subphase"] = "stage_b_mutating"
        write_fence(root, doc)
        return {"persisted": True, "violation": 0}
    if doc.get("subphase") == "stage_b_mutating":
        return {"persisted": True, "violation": 1}
    write_fence(root, doc)
    fresh = load_fence(root)
    violation = 1 if fresh.get("subphase") == "stage_b_mutating" else 0
    return {"persisted": False, "violation": violation}


def external_lock_continuous(pg, spec, phase):
    if phase == "writes-open":
        return spec["unrelated_db"] not in pg.revoked
    managed = all(db in pg.revoked for db in spec["apply_order"])
    return managed and spec["unrelated_db"] not in pg.revoked


def tree_hash(root):
    """Hash of every entry: name, type, mode, and content or link target."""
    digest = hashlib.sha256()
    base = Path(root)
    for path in sorted(base.rglob("*")):
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            kind, body = "link", os.fsencode(os.readlink(path))
        elif stat.S_ISDIR(info.st_mode):
            kind, body = "dir:%o" % stat.S_IMODE(info.st_mode), b""
        elif stat.S_ISREG(info.st_mode):
            content = hashlib.sha256()
            with open(path, "rb") as handle:
                for block in iter(lambda: handle.read(1 << 20), b""):
                    content.update(block)
            kind, body = "file:%o" % stat.S_IMODE(info.st_mode), content.digest()
        else:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "cold copy source holds a special file")
        for part in (os.fsencode(path.relative_to(base).as_posix()), kind.encode("ascii"), body):
            digest.update(b"%d:" % len(part) + part)
    return digest.hexdigest()


def _sync_tree(root):
    """Flush a finished copy, so that a published directory survives a power loss."""
    for path in [*Path(root).rglob("*"), Path(root)]:
        if path.is_symlink():
            continue
        handle = os.open(str(path), os.O_RDONLY)
        try:
            os.fsync(handle)
        finally:
            os.close(handle)


def _require_cold_source(src):
    if src.is_symlink() or not src.is_dir():
        raise UpdateError("UPDATE_PRECHECK_FAILED", "cold source is not a directory")
    if os.path.lexists(src / "postmaster.pid"):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "cold source has a live postmaster.pid")


def _publish_cold_copy(src, dst):
    """Copy beside the destination, verify, then rename. A failure leaves no destination."""
    src, dst = Path(src), Path(dst)
    if os.path.lexists(dst):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "cold destination already exists")
    _require_cold_source(src)
    staged = dst.with_name(".%s.mega2-cold-staged" % dst.name)
    if staged.is_symlink():
        raise UpdateError("UPDATE_PRECHECK_FAILED", "cold staging path is a symlink")
    if staged.exists():
        # Left by an interrupted copy of this same function.
        shutil.rmtree(staged)
    try:
        before = tree_hash(src)
        shutil.copytree(src, staged, symlinks=True)
        # A server that started during the copy would show here.
        _require_cold_source(src)
        if tree_hash(staged) != before or tree_hash(src) != before:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "cold copy is not byte-identical")
        _sync_tree(staged)
        if os.path.lexists(dst):
            raise UpdateError("UPDATE_PRECHECK_FAILED", "cold destination already exists")
        os.rename(staged, dst)
        _sync_directory(dst.parent)
    except BaseException as exc:
        shutil.rmtree(staged, ignore_errors=True)
        if isinstance(exc, OSError):
            raise UpdateError("UPDATE_PRECHECK_FAILED", "cold copy failed: %s" % exc) from exc
        raise
    return before


def _sync_directory(path):
    handle = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def cold_pgdata_rollback(src, dst, *, bridge_recorded, bridge_live, probe=None, requested=None,
                         expected=None, identity_recorded=None, identity_live=None,
                         needs_rebind=False, dep_dl_07=False, physical_binding=False,
                         pg=None, expected_catalog=None, images=None):
    needs_rebind = needs_rebind or physical_binding
    if needs_rebind and not dep_dl_07:
        raise UpdateError("MEGA2_IDENTITY_REBIND_UNSUPPORTED", "physical binding without DEP-DL-07")
    if bridge_recorded != bridge_live:
        raise UpdateError("MEGA2_IDENTITY_REBIND_UNSUPPORTED", "bridge IP drift")
    if identity_recorded is not None or identity_live is not None:
        sql_catalog_oracle(identity_recorded, identity_live, pg=pg, expected=expected_catalog)
    if probe is not None:
        gc06_stub(probe, requested, expected, images)
    if needs_rebind and dep_dl_07:
        return {"code": "DEFER-DL-04", "copied": False}
    return {"code": "OK", "copied": True, "hash": _publish_cold_copy(src, dst)}


def rollback_rebind(spec, docker, root, pg, src=None, dst=None):
    if spec.get("physical_binding") and not spec.get("dep_dl_07"):
        raise UpdateError("MEGA2_IDENTITY_REBIND_UNSUPPORTED", "physical binding without DEP-DL-07")
    if src is not None and dst is not None:
        return cold_pgdata_rollback(
            src,
            dst,
            bridge_recorded=spec.get("bridge_recorded"),
            bridge_live=spec.get("bridge_live"),
            probe=spec.get("help_probe"),
            requested=spec.get("requested_target", spec.get("target_server_address")),
            expected=spec.get("target_server_address"),
            identity_recorded=spec.get("pg_identity_recorded"),
            identity_live=spec.get("pg_identity_live"),
            needs_rebind=bool(spec.get("needs_rebind")),
            dep_dl_07=bool(spec.get("dep_dl_07")),
        )
    if spec.get("needs_rebind") and not spec.get("dep_dl_07"):
        raise UpdateError("MEGA2_IDENTITY_REBIND_UNSUPPORTED", "DEP-DL-07 missing")
    if spec.get("needs_rebind") and spec.get("dep_dl_07"):
        return {"code": "DEFER-DL-04", "latest_mutations": list(docker.latest_mutations)}
    return {"code": "OK", "latest_mutations": list(docker.latest_mutations)}


def transition_residue(root, docker, spec=None):
    names = []
    if fence_path(root).exists():
        names.append(FENCE_NAME)
    root = Path(root)
    for path in sorted(root.glob("rollback-compose-*.yml")):
        names.append(path.name)
    for path in sorted(root.glob("candidate-compose-*.yml")):
        names.append(path.name)
    if docker is not None:
        names.extend(sorted(tag_residue(docker)))
    if spec is not None:
        owned = set(_owned_compose_names(spec)) | {FENCE_NAME}
        names = [name for name in names if name in owned or _owned_tag(spec, name)]
    return names


def cleanup_transition(spec, root, docker, keep_pin=True):
    root = Path(root)
    fence = load_fence(root)
    if fence and not _fence_owned(spec, fence):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "foreign update fence")
    _remove_transition_artifacts(root, docker, spec)
    if not keep_pin:
        (root / "pinned-images-override.yml").unlink(missing_ok=True)
    _clear_fence(root)
    return transition_residue(root, docker, spec)


def finalize_rollback(spec, root, docker, pg):
    mf = _manifest()
    path = mf.manifest_path(root)
    document = mf.load_manifest(path)
    fence = load_fence(root)
    if not document or not _fence_owned(spec, fence) or document.get("project") != spec["project"]:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "rollback ownership is unproven")
    before = fence.get("pre_update_pins")
    pinned = dict((before if isinstance(before, dict) else document.get("pinned_images")) or {})
    current = {}
    starts = []
    for svc in spec["services"]:
        if not svc.get("existed", True):
            continue
        name = svc["name"]
        policy, running, old = _service_restart_record(spec, fence, svc)
        if not old or old != _service_pin_id(spec, svc, False):
            raise UpdateError("ROLLBACK_IMAGE_MISSING", "rollback image identity disagrees")
        pinned[name] = _rollback_pin(svc, old, pinned.get(name))
        current[name] = old
        for command in (["tag", old, "mega2-active/%s/%s:current" % (spec["project"], name)],
                        ["update", "--restart=" + policy, name]):
            rc, _, err = docker.run(command)
            if rc:
                raise UpdateError("UPDATE_PRECHECK_FAILED", err or "rollback command failed")
        if running:
            starts.append(name)
    # A started service writes at once, so the drain has to come first.
    writers = _drain_managed(pg, spec)
    restore_sql_route(spec, fence, docker, pg)
    for name in sorted(starts, key=lambda item: item != spec.get("sql_service")):
        rc, _, err = docker.run(["start", name])
        if rc:
            raise UpdateError("UPDATE_PRECHECK_FAILED", err or "rollback command failed")
    _require_current_tags(spec, docker, current)
    text = render_rollback_pin(pinned)
    atomic_write(Path(root) / "pinned-images-override.yml", text)
    document["pinned_images"] = pinned
    _sync_update_manifest(mf, path, document)
    residue = cleanup_transition(spec, root, docker, keep_pin=True)
    return {"pinned": pinned, "writers": writers, "residue": residue, "text": text,
            "generation": document["generation"], "current": current}


def assert_digest_locked(spec, observations, *, recorded=None):
    """Every stage must show the recorded image, or the recorded image of each service."""
    expected = recorded or spec["candidate_image_id"]
    for stage in ("stage_a", "before_start", "start"):
        if observations[stage] != expected:
            raise UpdateError(
                "IMAGE_DRIFT_BLOCKED",
                "deploy-local.sh update refused because the candidate digest drifted at %s" % stage,
            )
    return True


def prepare_switch(docker, names, *, spec=None):
    for name in list(names):
        if spec is not None and not _owned_helper_name(spec, name):
            raise UpdateError("UPDATE_PRECHECK_FAILED", "foreign stage B helper")
        if name in docker.containers:
            for op in ("stop", "rm"):
                rc, _, err = docker.run([op, name])
                if rc:
                    raise UpdateError("UPDATE_PRECHECK_FAILED", err or "helper cleanup failed")
    return [name for name in names if name in docker.containers]


def website_command():
    return _compose().website_db_init_command()


def render_steady_pin(spec, candidate=True):
    pinned = {svc["name"]: _service_pin_id(spec, svc, candidate)
              for svc in spec["services"] if svc.get("existed", True)}
    return _compose().render_update_pinned_override(
        pinned, website_bypass=True, include_website=spec.get("mode") == "megaui",
        website_image=pinned.get("website-db-init") or spec.get("helper_image"),
    )


def commit_writes_open(spec, root, docker, pg, dir_sync=None):
    mf = _manifest()
    path = mf.manifest_path(root)
    document = mf.load_manifest(path)
    doc = load_fence(root) or new_fence(spec)
    if (not document or document.get("project") != spec["project"]
            or document.get("generation") != spec["generation"] or not _fence_owned(spec, doc)):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "stale writes-open identity")
    doc["orig_managed_db_acl"] = _writes_open_preimage(spec, root, pg)
    identity = spec.get("pg_identity_recorded")
    if not identity:
        raise UpdateError("PG_IDENTITY_METADATA_MISMATCH", "recorded PostgreSQL identity is missing")
    if not doc.get("outbox_fingerprint"):
        doc["outbox_fingerprint"] = pg.outbox_fingerprint()
    pinned, ids = _candidate_pins(spec, document.get("pinned_images"))
    start = len(docker.calls)
    for name, image in ids.items():
        rc, _, err = docker.run(["tag", image, "mega2-active/%s/%s:current" % (spec["project"], name)])
        if rc:
            raise UpdateError("UPDATE_PRECHECK_FAILED", err or "candidate tag failed")
    _refuse_own_latest(docker, start)
    _require_current_tags(spec, docker, ids)
    text = render_steady_pin(spec)
    atomic_write(Path(root) / "pinned-images-override.yml", text)
    document.update(pinned_images=pinned, generation=spec["generation"] + 1,
                    writes_open_tx=spec["tx_id"], writes_open_unlocked=False,
                    pg_identity_recorded=str(identity))
    doc.update(pg_identity_recorded=str(identity), subphase="writes-open", pinned_images=pinned, writes_open_unlocked=False,
               writes_open_commit={"tx_id": spec["tx_id"], "project": spec["project"],
                                   "generation": document["generation"], "pinned_ids": ids})
    write_fence(root, doc)
    _sync_update_manifest(mf, path, document, dir_sync=dir_sync)
    unlocked = unlock_after_writes_open(spec, root, docker, pg)
    unlocked["text"] = text
    unlocked["pinned"] = pinned
    unlocked["generation"] = document["generation"]
    return unlocked


def resume_writes_open(spec, root, docker, pg, dir_sync=None):
    mf = _manifest()
    path = mf.manifest_path(root)
    if mf.pending_sync(path):
        mf.complete_pending_sync(path, dir_sync=dir_sync)
    return unlock_after_writes_open(spec, root, docker, pg)


def unlock_after_writes_open(spec, root, docker, pg):
    mf = _manifest()
    path = mf.manifest_path(root)
    if mf.pending_sync(path):
        return {"unlocked": False, "pending": True, "grants": []}
    document = mf.load_manifest(path) or {}
    if document.get("writes_open_unlocked") and document.get("writes_open_tx") == spec["tx_id"]:
        # A crash after the record leaves only the fence. Finish the removal.
        if load_fence(root) is not None:
            cleanup_transition(spec, root, docker, keep_pin=True)
        return {
            "unlocked": True,
            "duplicate": True,
            "generation": document.get("generation"),
            "grants": list(pg.grants),
            "production_opens": pg.production_opens,
            "outbox": list(pg.outbox),
        }
    doc = load_fence(root) or {}
    if doc.get("subphase") != "writes-open":
        raise UpdateError("PHASE_REGRESSION", "external PG unlock requires a committed writes-open phase")
    if not _commit_evidence(spec, document, doc):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "writes-open manifest and fence disagree")
    committed = doc["writes_open_commit"]["pinned_ids"]
    known = {svc["name"] for svc in spec.get("services") or [] if svc.get("existed", True)}
    if set(committed) != known:
        raise UpdateError("RESIDUAL_FENCE_STATE", "service inventory differs from the committed update: %s" % (
            ", ".join(sorted(set(committed) ^ known))))
    _require_current_tags(spec, docker, committed)
    preimage = doc.get("orig_managed_db_acl") or {}
    for db in spec["managed_dbs"]:
        if not preimage.get(db):
            raise UpdateError("UPDATE_PRECHECK_FAILED", "ACL preimage is incomplete")
        _read_datacl(pg, db)
    if external_lock_held(pg, spec) and verify_outbox(pg, doc)["delta"]:
        # After the first unlock the services may write, so only a locked
        # outbox has to match.
        raise UpdateError("UPDATE_PRECHECK_FAILED", "outbox changed during the update")
    # A service cannot become healthy while its role lacks CONNECT.
    restored = restore_acl_preimage(pg, spec, preimage)
    restore_sql_route(spec, doc, docker, pg)
    reopen_production_services(spec, root, docker)
    if spec.get("sql_service"):
        pg.wait_ready()
    _open_production_entry(pg)
    _remove_transition_artifacts(root, docker, spec)
    document["writes_open_unlocked"] = True
    document.setdefault("manifest_version", 1)
    document.setdefault("project", spec["project"])
    _sync_update_manifest(mf, path, document)
    cleanup_transition(spec, root, docker, keep_pin=True)
    return {
        "unlocked": True,
        "duplicate": False,
        "generation": document.get("generation"),
        "restored": restored,
        "grants": list(pg.grants),
        "production_opens": pg.production_opens,
        "outbox": list(pg.outbox),
        "residue": transition_residue(root, docker, spec),
        "pin": (Path(root) / "pinned-images-override.yml").is_file(),
    }



def dsn_user(dsn):
    parts = urlsplit(str(dsn))
    userinfo, sep, _host = parts.netloc.rpartition("@")
    if not sep:
        return ""
    return unquote(userinfo.split(":", 1)[0])


def admin_dsn_sets_role(dsn):
    parts = urlsplit(str(dsn))
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        decoded_key = unquote(key)
        decoded_value = unquote(value)
        if decoded_key == "role":
            return True
        if decoded_key == "options":
            tokens = decoded_value.replace("+", " ").split()
            for index, token in enumerate(tokens):
                if token == "-c" and index + 1 < len(tokens) and tokens[index + 1].startswith("role="):
                    return True
                if token.startswith("role="):
                    return True
    return False


def _managed_set(spec):
    managed = list(spec.get("managed_dbs") or [])
    apply_order = list(spec.get("apply_order") or [])
    unrelated = spec.get("unrelated_db")
    if not managed or len(managed) != len(set(managed)):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "managed databases must be a unique set")
    if unrelated in managed or unrelated in apply_order:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "unrelated database B must stay writable")
    if set(apply_order) != set(managed):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "apply_order must name every managed database")
    return managed


def _control_and_migrator_roles(spec):
    roles = [spec.get("control_role")] + _migrator_roles(spec)
    ordered = []
    for role in roles:
        if role and role not in ordered:
            ordered.append(role)
    managed = set(spec.get("managed_roles") or [])
    if managed.intersection(ordered):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "control and migrator roles overlap managed roles")
    return ordered


def _privilege_rows(pg, db, roles):
    rows = pg.query(
        "SELECT r.rolname, has_database_privilege(r.rolname, %s, 'CONNECT') "
        "FROM pg_catalog.pg_roles r WHERE r.rolname = ANY(%s)",
        [db, list(roles)],
    )
    found = {}
    for item in rows or []:
        if item and len(item) >= 2:
            found[item[0]] = bool(item[1])
    return found


def apply_external_stage_b_lock(pg, spec):
    managed = _managed_set(spec)
    control_roles = _control_and_migrator_roles(spec)
    managed_roles = list(spec.get("managed_roles") or [])
    if not managed_roles:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "managed roles are missing")
    revoke_list = ", ".join(["PUBLIC"] + [quote_ident(role) for role in managed_roles])
    for db in spec["apply_order"]:
        pg.execute("REVOKE CONNECT ON DATABASE %s FROM %s" % (quote_ident(db), revoke_list), [db])
        held = _privilege_rows(pg, db, managed_roles)
        kept = _privilege_rows(pg, db, control_roles)
        if any(held.get(role, True) for role in managed_roles):
            raise UpdateError("UPDATE_PRECHECK_FAILED", "managed role retained CONNECT on %s" % db)
        if any(not kept.get(role, False) for role in control_roles):
            raise UpdateError("UPDATE_PRECHECK_FAILED", "control or migrator role lost CONNECT on %s" % db)
        for role in managed_roles:
            if pg.can_connect(role, db):
                raise UpdateError("UPDATE_PRECHECK_FAILED", "managed role can still connect to %s" % db)
        for role in control_roles:
            if not pg.can_connect(role, db) and role in getattr(pg, "connected_roles", []):
                raise UpdateError("UPDATE_PRECHECK_FAILED", "control role cannot connect to %s" % db)
    _scoped_terminate(pg, spec)
    prove_database_b_writable(pg, spec)
    return True


def prove_database_b_writable(pg, spec):
    """Read, write and restore a value on unrelated database B.

    The adapter creates the probe relation inside one transaction and rolls it
    back, so the proof needs no object that an operator planted in advance.
    """
    db = spec.get("unrelated_db")
    if not db:
        # The cluster has no unrelated database, so nothing can be affected.
        return True
    try:
        probe = pg.probe_database_writable(db)
    except Exception as exc:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "unrelated database B write failed") from exc
    if probe.get("database") != db or probe.get("before") is None:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "unrelated database B read failed")
    if probe.get("during") == probe["before"]:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "unrelated database B write failed")
    if probe.get("after") != probe["before"] or probe.get("residue"):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "unrelated database B write was not reversible")
    return True



def _repo_digest_guidance(spec, service=None):
    svc = service or ((spec.get("services") or [{}])[0])
    repo = (svc or {}).get("repo") or spec.get("repo") or "genedna/mega2"
    digest = str((svc or {}).get("repo_digest") or "")
    if digest.startswith("sha256:"):
        digest = digest.split(":", 1)[1]
    if not digest or digest == str(spec.get("candidate_digest") or "") or digest == str((svc or {}).get("old_image_id") or spec.get("old_image_id") or "").replace("sha256:", ""):
        recorded = str((svc or {}).get("repo_digest") or "")
        digest = recorded.split(":", 1)[-1] if recorded else ""
    if not digest:
        raise UpdateError("ROLLBACK_IMAGE_MISSING", "manual guidance %s@sha256:missing-repo-digest" % repo)
    return "manual guidance %s@sha256:%s" % (repo, digest)


def _service_old_image(spec, svc, doc):
    for snap in doc.get("services") or []:
        if snap.get("name") == svc.get("name") and snap.get("image_id"):
            return snap.get("old_image_id") or snap.get("image_id")
    return svc.get("old_image_id") or spec.get("old_image_id")


def _ensure_rollback_compose(spec, root, docker, doc):
    path = Path(root) / ("rollback-compose-%s.yml" % spec["tx_id"])
    lines = ["services:"]
    for svc in spec["services"]:
        if not svc.get("existed", True):
            continue
        tag = "mega2-rollback/%s/%s:%s" % (spec["project"], svc["name"], spec["tx_id"])
        lines.append("  %s:" % svc["name"])
        lines.append("    image: %s" % tag)
    if not path.is_file():
        atomic_write(path, "\n".join(lines) + "\n")
    text = path.read_text(encoding="utf-8")
    if "image:" not in text:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "rollback compose has no image pin")
    return path


def _remove_stage_b_helpers(docker, names):
    for name in list(names or []):
        present = name in docker.containers
        if present:
            rc, out, err = docker.run(["stop", name])
            if rc != 0 and name in docker.containers:
                raise UpdateError("UPDATE_PRECHECK_FAILED", err or out or "stage B helper stop failed")
            rc, out, err = docker.run(["rm", name])
            if rc != 0 and name in docker.containers:
                raise UpdateError("UPDATE_PRECHECK_FAILED", err or out or "stage B helper remove failed")
        if name in docker.containers:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "stage B helper %s is still present" % name)
    return True


def _dump_digest(path):
    """Hash a plain dump. pg_dump adds a random restrict token on each run."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for line in handle:
            if not line.startswith((b"\\restrict ", b"\\unrestrict ")):
                digest.update(line)
    return digest.hexdigest()


def _file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _dump_to(pg, db, path):
    """Dump one database to a new private file and make it durable."""
    path = Path(path)
    path.unlink(missing_ok=True)
    os.close(os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    try:
        pg.dump_database(db, path)
    except UpdateError:
        raise
    except Exception as exc:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "backup of %s failed: %s" % (db, exc)) from exc
    if path.stat().st_size == 0:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "backup of %s is empty" % db)
    with open(path, "rb") as handle:
        os.fsync(handle.fileno())
    _fsync_dir(path.parent)
    return path


def _backup_name(spec, index):
    return "stage-b-backup-%s-%d.sql" % (spec["tx_id"], index)


def capture_stage_b_backup(spec, root, pg):
    """Dump each managed database behind the write lock, before Stage B changes it."""
    databases = {}
    for index, db in enumerate(spec["managed_dbs"]):
        owners = pg.prove_restorable(db)
        path = _dump_to(pg, db, Path(root) / _backup_name(spec, index))
        databases[db] = {"file": path.name, "sha256": _file_sha256(path), "content_sha256": _dump_digest(path),
                         "owners": owners}
    return {"tx_id": spec["tx_id"], "generation": spec["generation"], "databases": databases}


def _verified_backup(spec, root, doc):
    record = doc.get("stage_b_backup")
    if not isinstance(record, dict) or not isinstance(record.get("databases"), dict):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "same-generation backup is missing")
    if record.get("tx_id") != spec["tx_id"] or record.get("generation") != spec["generation"]:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "backup belongs to another generation")
    if set(record["databases"]) != set(spec["managed_dbs"]):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "same-generation backup is incomplete")
    found = {}
    for index, db in enumerate(spec["managed_dbs"]):
        entry = record["databases"][db]
        path = Path(root) / _backup_name(spec, index)
        if entry.get("file") != path.name or path.is_symlink() or not path.is_file():
            raise UpdateError("UPDATE_PRECHECK_FAILED", "same-generation backup is missing for %s" % db)
        if _file_sha256(path) != entry.get("sha256") or _dump_digest(path) != entry.get("content_sha256"):
            raise UpdateError("UPDATE_PRECHECK_FAILED", "same-generation backup is damaged for %s" % db)
        found[db] = (path, entry["content_sha256"], entry.get("owners") or [])
    return found


def restore_same_generation_backup(pg, spec, doc, root):
    """Return each managed database to its pre-Stage B schema and data.

    Every backup is verified before the first write. A database that differs is
    restored and dumped again, and the new dump must equal the backup. A failure
    raises while the write lock and the fence are still in place.
    """
    if (doc or {}).get("subphase") != "stage_b_mutating":
        raise UpdateError("UPDATE_PRECHECK_FAILED", "same-generation restore requires stage_b_mutating")
    backups = _verified_backup(spec, root, doc)
    if not external_lock_held(pg, spec):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "restore requires the external write lock")
    restored = []
    for index, (db, (path, expected, owners)) in enumerate(backups.items()):
        check = Path(root) / ("stage-b-check-%s-%d.sql" % (spec["tx_id"], index))
        try:
            if _dump_digest(_dump_to(pg, db, check)) == expected:
                continue
            try:
                pg.restore_database(db, path, owners)
            except UpdateError:
                raise
            except Exception as exc:
                raise UpdateError("UPDATE_PRECHECK_FAILED", "backup restore failed for %s: %s" % (db, exc)) from exc
            if _dump_digest(_dump_to(pg, db, check)) != expected:
                raise UpdateError("UPDATE_PRECHECK_FAILED", "restored %s does not match its backup" % db)
            restored.append(db)
        finally:
            check.unlink(missing_ok=True)
    return {"verified": list(backups), "restored": restored}


SETTINGS_SQL = (
    "SELECT COALESCE(r.rolname, '') AS role, c.item AS item FROM pg_catalog.pg_db_role_setting s "
    "JOIN pg_catalog.pg_database d ON d.oid = s.setdatabase "
    "LEFT JOIN pg_catalog.pg_roles r ON r.oid = s.setrole "
    "CROSS JOIN LATERAL unnest(s.setconfig) WITH ORDINALITY AS c(item, position) "
    "WHERE d.datname = %s ORDER BY 1, c.position"
)
ROLE_NAMES_SQL = "SELECT oid, rolname FROM pg_catalog.pg_roles WHERE oid = ANY(%s)"
# These settings hold lists. ALTER ... SET takes each element as its own literal.
_LIST_SETTINGS = frozenset({
    "search_path", "session_preload_libraries", "local_preload_libraries", "temp_tablespaces",
    "datestyle", "unix_socket_directories",
})


def _setting_literals(name, value):
    if name.lower() not in _LIST_SETTINGS:
        return _sql_literal(value)
    items = _split_acl_text(value) if value else [""]
    return ", ".join(_sql_literal(item.strip().strip('"')) for item in items)


def _setting_rows(pg, db, recorded):
    """Flatten recorded settings to ``[(role name or '', 'name=value')]``."""
    rows = []
    oids = sorted({
        entry.get("role") for entry in recorded
        if isinstance(entry, dict) and isinstance(entry.get("role"), int) and entry.get("role")
    })
    names = {}
    if oids:
        names = {int(row[0]): row[1] for row in pg.query(ROLE_NAMES_SQL, [oids])}
    for entry in recorded:
        if not isinstance(entry, dict):
            raise UpdateError("UPDATE_PRECHECK_FAILED", "settings preimage is malformed for %s" % db)
        role = entry.get("role")
        if role in (0, None):
            role = ""
        elif isinstance(role, int):
            if role not in names:
                raise UpdateError("UPDATE_PRECHECK_FAILED", "settings preimage names a missing role for %s" % db)
            role = names[role]
        for item in entry.get("config") or []:
            if not isinstance(item, str) or "=" not in item:
                raise UpdateError("UPDATE_PRECHECK_FAILED", "settings preimage is malformed for %s" % db)
            rows.append((role, item))
    return sorted(rows)


def _live_settings(pg, db):
    return sorted((str(row[0] or ""), str(row[1])) for row in pg.query(SETTINGS_SQL, [db]))


def _setting_target(db, role):
    if role:
        return "ALTER ROLE %s IN DATABASE %s" % (quote_ident(role), quote_ident(db))
    return "ALTER DATABASE %s" % quote_ident(db)


def _setting_name(item):
    name = item.partition("=")[0]
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*", name):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "setting name is not usable")
    return name


def restore_database_settings(pg, db, recorded):
    """Make the live per-database settings equal the recorded rows, then re-read them."""
    wanted = _setting_rows(pg, db, recorded)
    live = _live_settings(pg, db)
    kept = {(role, _setting_name(item)) for role, item in wanted}
    for role, item in live:
        name = _setting_name(item)
        if (role, name) not in kept:
            pg.execute("%s RESET %s" % (_setting_target(db, role), name))
    for role, item in wanted:
        if (role, item) not in live:
            name = _setting_name(item)
            value = item.partition("=")[2]
            pg.execute("%s SET %s TO %s" % (_setting_target(db, role), name, _setting_literals(name, value)))
    if _live_settings(pg, db) != wanted:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "database settings were not restored for %s" % db)
    return wanted


def restore_database_preimage(pg, spec, doc):
    """Restore settings in reverse ``apply_order``, then the role limits.

    CONNECT returns later. A failure here leaves the databases closed.
    """
    preimage = doc.get("orig_managed_db_acl") or {}
    settings = doc.get("orig_managed_db_settings")
    limits = doc.get("orig_role_connlimits")
    managed = list(spec["managed_dbs"])
    if set(preimage) != set(managed):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "ACL preimage is incomplete")
    if settings is not None and set(settings) != set(managed):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "settings preimage is incomplete")
    if settings is not None:
        for db in reversed(list(spec["apply_order"])):
            restore_database_settings(pg, db, list(settings.get(db) or []))
    if limits:
        sql = "SELECT rolname, rolconnlimit FROM pg_catalog.pg_roles WHERE rolname = ANY(%s)"
        live = {row[0]: int(row[1]) for row in pg.query(sql, [list(limits)])}
        for role, value in limits.items():
            if live.get(role) != value:
                # Only a drifted role is altered. The control role may not own the rest.
                pg.execute("ALTER ROLE %s CONNECTION LIMIT %d" % (quote_ident(role), int(value)))
        got = {row[0]: int(row[1]) for row in pg.query(sql, [list(limits)])}
        for role, value in limits.items():
            if got.get(role) != value:
                raise UpdateError("UPDATE_PRECHECK_FAILED", "role connection limit was not restored for %s" % role)



def _image_ls_map(docker):
    rc, out, err = docker.run(["image", "ls", "--format", "{{.Repository}}:{{.Tag}} {{.ID}}"])
    if rc != 0:
        raise UpdateError("UPDATE_PRECHECK_FAILED", err or "image ls failed")
    mapped = {}
    for line in (out or "").splitlines():
        parts = line.split()
        if len(parts) >= 2:
            mapped[parts[0]] = parts[1]
        elif parts:
            mapped[parts[0]] = ""
    return mapped


def _latest_argv(argv):
    parts = [str(part) for part in (argv or [])]
    if not parts or parts[0] not in {"tag", "pull", "rmi"}:
        return False
    return any(part.endswith(":latest") for part in parts[1:])


def _own_latest_mutations(docker, start=0):
    found = []
    for argv in list(getattr(docker, "calls", []) or [])[start:]:
        if _latest_argv(argv):
            found.append(list(argv))
    return found


def _refuse_own_latest(docker, start=0):
    leaked = _own_latest_mutations(docker, start)
    if leaked:
        raise UpdateError("LATEST_TAG_MUTATED", "this operation issued a floating :latest command")
    return leaked


def _has_metadata_namespace(pg):
    rows = pg.query("SELECT to_regclass(%s) AS namespace_regclass", ["mst2_metadata_namespace"])
    row = _catalog_row(rows, 1, "UPDATE_PRECHECK_FAILED", "metadata namespace catalog row is missing")
    return row[0] not in (None, "")


def read_sql_catalog(pg, database="mega"):
    namespace_rows = pg.query("SELECT to_regclass(%s) AS namespace_regclass", ["mst2_metadata_namespace"])
    database_rows = pg.query("SELECT oid FROM pg_database WHERE datname = %s", [database])
    schema_rows = pg.query(
        "SELECT n.oid AS oid FROM pg_namespace n JOIN pg_class c ON c.relnamespace = n.oid WHERE c.oid = to_regclass(%s)",
        ["mst2_metadata_namespace"],
    )
    function_rows = pg.query(
        "SELECT pg_get_functiondef(%s::regprocedure) AS functiondef",
        ["mst2_route_scope_valid(text)"],
    )
    address_rows = pg.query("SELECT inet_server_addr() AS server_address")
    namespace = _catalog_row(namespace_rows, 1, "UPDATE_PRECHECK_FAILED", "metadata namespace catalog row is missing")[0]
    database_oid = _catalog_row(database_rows, 1, "UPDATE_PRECHECK_FAILED", "database oid catalog row is missing")[0]
    schema_oid = _catalog_row(schema_rows, 1, "UPDATE_PRECHECK_FAILED", "schema oid catalog row is missing")[0]
    functiondef = _catalog_row(function_rows, 1, "UPDATE_PRECHECK_FAILED", "route function catalog row is missing")[0]
    address = _catalog_row(address_rows, 1, "UPDATE_PRECHECK_FAILED", "bound server address catalog row is missing")[0]
    if not namespace or database_oid is None or schema_oid is None or not functiondef or address in (None, ""):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "SQL catalog oracle evidence is incomplete")
    return {
        "namespace": namespace,
        "database_oid": database_oid,
        "schema_oid": schema_oid,
        "functiondef": functiondef,
        "server_address": address,
    }


def _bridge_pair(recorded, live):
    if recorded in (None, "") or live in (None, ""):
        raise UpdateError("MEGA2_IDENTITY_REBIND_UNSUPPORTED", "bridge address evidence is missing")
    if str(recorded) != str(live):
        raise UpdateError("MEGA2_IDENTITY_REBIND_UNSUPPORTED", "bridge IP drift")
    return str(recorded), str(live)


def _recorded_probe(spec, root):
    doc = load_fence(root) or {}
    return doc.get("help_probe") or spec.get("help_probe")


def _needs_identity_recovery(spec):
    return bool(spec.get("needs_rebind") or spec.get("physical_binding"))


def _rollback_rebind_gate(spec, docker, root, pg):
    _bridge_pair(spec.get("bridge_recorded"), spec.get("bridge_live"))
    recovering = _needs_identity_recovery(spec)
    has_dep = bool(spec.get("dep_dl_07"))
    if recovering and not has_dep:
        raise UpdateError("MEGA2_IDENTITY_REBIND_UNSUPPORTED", "physical binding without DEP-DL-07")
    requested = spec.get("requested_target", spec.get("target_server_address"))
    expected = spec.get("target_server_address")
    probe = _recorded_probe(spec, root)
    sql_catalog_oracle(
        spec.get("pg_identity_recorded"),
        spec.get("pg_identity_live"),
        pg=pg,
        expected=spec.get("pg_catalog_recorded"),
    )
    if recovering or (requested is not None and expected is not None and requested != expected):
        if probe is None:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "fence help_probe is missing")
        gc06_stub(probe, requested, expected, _probe_images(spec, load_fence(root)))
    if recovering and has_dep:
        src = spec.get("pgdata_src")
        dst = spec.get("pgdata_dst")
        if spec.get("physical_binding") and src and dst:
            return {"code": "OK", "recover": True, "latest_mutations": []}
        raise UpdateError("DEFER-DL-04", "positive rebind remains deferred")
    return {"code": "OK", "recover": False, "latest_mutations": []}


def _publish_cold_pgdata(spec, docker, root, pg):
    src = spec.get("pgdata_src")
    dst = spec.get("pgdata_dst")
    if not src or not dst:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "physical recovery paths are missing")
    probe = _recorded_probe(spec, root)
    if probe is None:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "fence help_probe is missing")
    return cold_pgdata_rollback(
        src,
        dst,
        bridge_recorded=spec.get("bridge_recorded"),
        bridge_live=spec.get("bridge_live"),
        probe=probe,
        requested=spec.get("requested_target", spec.get("target_server_address")),
        expected=spec.get("target_server_address"),
        images=_probe_images(spec, load_fence(root)),
        identity_recorded=spec.get("pg_identity_recorded"),
        identity_live=spec.get("pg_identity_live"),
        needs_rebind=False,
        dep_dl_07=True,
        physical_binding=False,
        pg=pg,
        expected_catalog=spec.get("pg_catalog_recorded"),
    )



def _owned_compose_names(spec):
    tx_id = spec["tx_id"]
    return ["rollback-compose-%s.yml" % tx_id, "candidate-compose-%s.yml" % tx_id]


def _owned_tag(spec, tag):
    project = spec["project"]
    tx_id = spec["tx_id"]
    prefixes = (
        "mega2-rollback/%s/" % project,
        "mega2-candidate/%s/" % project,
    )
    return str(tag).startswith(prefixes) and str(tag).endswith(":" + tx_id)


def _recorded_service(spec, doc, name):
    for source in (doc.get("pre_stop_services"), doc.get("services"), spec.get("services")):
        for item in source or []:
            if item.get("name") == name:
                return item
    return None


def _service_restart_record(spec, doc, svc):
    recorded = None
    for source in (doc.get("pre_stop_services"),):
        for item in source or []:
            if item.get("name") == svc["name"]:
                recorded = item
                break
    if recorded is None:
        fence_item = None
        for item in doc.get("services") or []:
            if item.get("name") == svc["name"]:
                fence_item = item
                break
        if fence_item and fence_item.get("restart_policy") not in (None, "no"):
            recorded = fence_item
        else:
            recorded = svc
    policy = recorded.get("restart_policy")
    if not policy or policy == "no" and not doc.get("pre_stop_services"):
        policy = svc.get("restart_policy")
    if not policy:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "restart policy evidence is missing for %s" % svc["name"])
    flag = recorded.get("was_running", recorded.get("running"))
    if not isinstance(flag, bool):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "was_running evidence is not boolean for %s" % svc["name"])
    if "was_running" in svc and not isinstance(svc.get("was_running"), bool):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "was_running evidence is not boolean for %s" % svc["name"])
    if isinstance(svc.get("was_running"), bool) and isinstance(recorded.get("was_running"), bool) and svc.get("was_running") != recorded.get("was_running") and doc.get("pre_stop_services"):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "was_running evidence disagrees for %s" % svc["name"])
    return policy, flag, recorded.get("old_image_id") or svc.get("old_image_id") or spec.get("old_image_id")


def render_rollback_pin(pinned):
    lines = ["services:"]
    for name in sorted(pinned):
        entry = pinned[name]
        image_id = entry.get("image_id") if isinstance(entry, dict) else entry
        if not image_id or str(image_id).endswith(":latest"):
            raise UpdateError("UPDATE_PRECHECK_FAILED", "rollback pin requires an immutable image id")
        lines.append("  %s:" % name)
        lines.append("    image: %s" % image_id)
        lines.append("    pull_policy: never")
    return "\n".join(lines) + "\n"



def _outbox_digest(rows):
    """Count and hash of outbox rows. The fence never stores row contents."""
    packed = sorted(json.dumps(row, sort_keys=True, default=str) for row in rows)
    return {"count": len(packed), "sha256": hashlib.sha256("\n".join(packed).encode("utf-8")).hexdigest()}


def verify_outbox(pg, fence):
    """Compare the production outbox with the fingerprint taken behind the fence."""
    before = (fence or {}).get("outbox_fingerprint")
    if not isinstance(before, dict) or not before.get("sha256"):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "outbox fingerprint is missing")
    after = pg.outbox_fingerprint()
    return {"before": before, "after": after, "delta": int(before != after)}


def _owned_helper_name(spec, name):
    prefix = "%s-stage-b-" % spec["project"]
    return str(name).startswith(prefix) and str(name).endswith("-%s" % spec["tx_id"])


def _service_pin_id(spec, svc, candidate=True):
    if candidate:
        return svc.get("candidate_image_id") or spec.get("candidate_image_id")
    return svc.get("old_image_id") or spec.get("old_image_id")


def _candidate_ids(spec, docker):
    """Image behind each candidate tag. An untagged service keeps its image."""
    tags = _refresh_tag_inventory(docker)
    found = {}
    for svc in spec["services"]:
        if not svc.get("existed", True) or svc.get("candidate_keep_current"):
            continue
        tag = "mega2-candidate/%s/%s:%s" % (spec["project"], svc["name"], spec["tx_id"])
        found[svc["name"]] = tags.get(tag)
    return found


def _drifted(stage):
    return UpdateError(
        "IMAGE_DRIFT_BLOCKED",
        "deploy-local.sh update refused because the candidate digest drifted at %s" % stage,
    )


def _expected_images(spec):
    """The recorded candidate of each updated service."""
    return {svc["name"]: _service_pin_id(spec, svc) for svc in spec["services"]
            if svc.get("existed", True) and not svc.get("candidate_keep_current")}


def _observe_candidate(spec, docker, fence, stage):
    """Read the candidate image of each updated service now."""
    recorded = fence.get("candidate_image_id") or spec.get("candidate_image_id")
    if spec.get("candidate_image_id") and recorded != spec["candidate_image_id"]:
        raise _drifted("stage_a")
    frozen = dict(fence.get("candidate_images") or {})
    tagged = _candidate_ids(spec, docker)
    live = {}
    for name, expected in _expected_images(spec).items():
        if tagged.get(name) is None and name in frozen:
            raise _drifted(stage)
        live[name] = tagged.get(name) or expected
        if live[name] != expected or docker.run(["image", "inspect", expected])[0] != 0:
            raise _drifted(stage)
    return live


def _catalog_lock_held(pg, spec):
    roles = list(spec.get("managed_roles") or [])
    for db in spec["apply_order"]:
        rows = pg.query(
            "SELECT rolname, has_database_privilege(rolname, %s, 'CONNECT') "
            "FROM pg_catalog.pg_roles WHERE rolname = ANY(%s)",
            [db, roles],
        )
        if not rows or {row[0] for row in rows if row} != set(roles):
            raise UpdateError("UPDATE_PRECHECK_FAILED", "CONNECT privilege catalog row is missing")
        for row in rows:
            if len(row) < 2 or row[1] is not False:
                return False
    return spec.get("unrelated_db") not in getattr(pg, "revoked", set())


def prepare_commit(spec, root, docker, pg, observations=None):
    doc = load_fence(root)
    if not doc:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "pre-switch fence is missing")
    if doc.get("project") not in (None, spec["project"]) or doc.get("tx_id") not in (None, spec["tx_id"]) or doc.get("generation") not in (None, spec["generation"]):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "stale pre-switch identity")
    if doc.get("subphase") not in {"fencing_services_and_db", "stage_b_mutating"}:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "pre-switch phase is not fenced")
    start_calls = len(getattr(docker, "calls", []) or [])
    grants_before = list(pg.grants)
    recorded = doc.get("candidate_image_id") or spec.get("candidate_image_id")
    expected = _expected_images(spec)
    observed = {"stage_a": dict(doc.get("candidate_images") or dict.fromkeys(expected, recorded)),
                "before_start": _observe_candidate(spec, docker, doc, "before_start")}
    decision = classify_row(spec)
    restore_entries = data_restore_entries(spec)
    if decision.get("bypass_stage_b") and restore_entries:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "zero-delta row entered data restore")
    if not _catalog_lock_held(pg, spec):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "external PG write lock is not held")
    helpers = list(doc.get("stage_b_helpers") or [])
    service_names = {svc["name"] for svc in spec.get("services") or []}
    for name in helpers:
        if name in service_names or not _owned_helper_name(spec, name):
            raise UpdateError("UPDATE_PRECHECK_FAILED", "stage_b_helpers contains a foreign container")
    prepare_switch(docker, helpers, spec=spec)
    live_helpers = [name for name in docker.containers if _owned_helper_name(spec, name)]
    if live_helpers:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "stage_b_helpers remain before the switch")
    if not doc.get("stage_b_helpers"):
        clone = verify_outbox(pg, doc)
        if clone["delta"] != 0:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "production outbox changed behind the fence")
    else:
        # A migration may add outbox columns. Unlock compares with this sample.
        doc["outbox_fingerprint"] = pg.outbox_fingerprint()
        clone = verify_outbox(pg, doc)
    if list(pg.grants) != grants_before or not _catalog_lock_held(pg, spec):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "external PG write lock was interrupted")
    _refuse_own_latest(docker, start_calls)
    if doc.get("subphase") == "stage_b_mutating" and doc.get("website_db_init_completed") is not True and (
        spec.get("needs_mega2_migration") or spec.get("needs_website_db_init_change")
    ):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "website-db-init bypass requires a finished migration")
    observed["start"] = _observe_candidate(spec, docker, doc, "start")
    observed.update(observations or {})
    assert_digest_locked(spec, observed, recorded=expected)
    text = render_steady_pin(spec, candidate=True)
    if spec.get("mode") != "storage-only" and 'command: ["/bin/sh", "-c", "exit 0"]' not in text:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "website-db-init bypass command is missing")
    if text.count("  website-db-init:") > 1:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "website-db-init override is duplicated")
    doc["commit_prepared"] = True
    doc["candidate_image_id"] = recorded
    write_fence(root, doc)
    return {
        "helpers": live_helpers,
        "lock_held": True,
        "clone": clone,
        "observations": observed,
        "restore_entries": restore_entries,
        "text": text,
        "latest_mutations": _own_latest_mutations(docker, start_calls),
    }



def _acl_holders(raw):
    text = str(raw or "").strip()
    if text.startswith("{") and text.endswith("}"):
        text = text[1:-1]
    holders = []
    if not text or text == "revoked":
        return holders
    for item in text.split(","):
        item = item.strip().strip('"')
        if not item:
            continue
        name = item.split("=", 1)[0]
        holders.append("PUBLIC" if name in ("", "public") else name)
    return holders


def _acl_connect_holders(raw):
    if isinstance(raw, list):
        holders = []
        for entry in _normalize_datacl(raw):
            if "c" in entry.rsplit("=", 1)[1].split("/", 1)[0]:
                holders.extend(_acl_roles([entry]) or {"PUBLIC"})
        return holders
    if raw in (None, "", "revoked"):
        return []
    text = str(raw).strip()
    if text.startswith("{") and text.endswith("}"):
        text = text[1:-1]
    holders = []
    if not text or text == "revoked":
        return holders
    for item in text.split(","):
        item = item.strip().strip('"')
        if not item or "=" not in item:
            continue
        name, rest = item.split("=", 1)
        privs = rest.split("/", 1)[0]
        if "c" not in privs.lower():
            continue
        holders.append("PUBLIC" if name in ("", "public") else name)
    return holders


def _refresh_tag_inventory(docker):
    if docker is None:
        return {}
    refresh = getattr(docker, "refresh_tags", None)
    if callable(refresh):
        refresh()
    tags = getattr(docker, "tags", None)
    if tags is None:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "image inventory is unavailable")
    return tags


def _require_current_tags(spec, docker, pinned_ids):
    tags = _refresh_tag_inventory(docker)
    for svc in spec.get("services") or []:
        if not svc.get("existed", True):
            continue
        tag = "mega2-active/%s/%s:current" % (spec["project"], svc["name"])
        expected = pinned_ids.get(svc["name"])
        live = tags.get(tag)
        if live != expected:
            rc, out, err = docker.run(["image", "inspect", tag, "--format", "{{.Id}}"])
            inspected = (out or "").strip()
            if rc != 0 or inspected != expected:
                raise UpdateError("UPDATE_PRECHECK_FAILED", err or "current tag readback failed for %s" % svc["name"])
    return tags


def _pin_object(spec, svc, image_id, previous=None):
    prior = previous if isinstance(previous, dict) else {}
    image_ref = prior.get("image_ref") or svc.get("tag") or svc.get("image") or image_id
    repo_digests = list(svc.get("repo_digests") or [])
    if not repo_digests and svc.get("repo_digest"):
        repo_digests = [svc.get("repo_digest")]
    if not repo_digests:
        repo_digests = list(prior.get("repo_digests") or [])
    entry = {
        "image_id": image_id,
        "image_ref": image_ref,
        "repo_digests": repo_digests,
    }
    registry = svc.get("registry_digest") or svc.get("repo_digest")
    if registry and str(registry) != str(image_id):
        entry["digest"] = registry if str(registry).startswith("sha256:") else "sha256:" + str(registry).split(":")[-1]
    elif prior.get("digest") and prior.get("image_id") == image_id and prior.get("digest") != image_id:
        entry["digest"] = prior.get("digest")
    return entry


def _old_pin(svc, image_id, previous=None):
    """The pin of the installed image, from facts taken before the candidate."""
    source = svc.get("pre_update") or svc
    return _pin_object(None, {key: source.get(key) for key in ("tag", "image", "repo_digest", "repo_digests")},
                       image_id, previous)


def _rollback_pin(svc, image_id, saved):
    """The saved pin as a whole. Its fields must all describe one image."""
    if isinstance(saved, dict) and saved.get("image_id") == image_id:
        return saved
    return _old_pin(svc, image_id)


def _pre_update_pins(spec, previous):
    """The whole pin map as it has to be after a rollback."""
    pins = dict(previous or {})
    for svc in spec.get("services") or []:
        old = _service_pin_id(spec, svc, False)
        if svc.get("existed", True) and old:
            pins[svc["name"]] = _rollback_pin(svc, old, pins.get(svc["name"]))
    return pins


def _candidate_pins(spec, previous=None):
    previous = dict(previous or {})
    pinned = dict(previous)
    ids = {}
    for svc in spec["services"]:
        if not svc.get("existed", True):
            continue
        image_id = _service_pin_id(spec, svc, candidate=True)
        if not image_id or str(image_id).endswith(":latest"):
            raise UpdateError("UPDATE_PRECHECK_FAILED", "candidate image id is missing or floating")
        pinned[svc["name"]] = _pin_object(spec, svc, image_id, previous.get(svc["name"]))
        ids[svc["name"]] = image_id
    return pinned, ids


def _pin_ids(pinned):
    found = {}
    for name, entry in dict(pinned or {}).items():
        if isinstance(entry, dict):
            found[name] = entry.get("image_id")
        else:
            found[name] = entry
    return found


def _writes_open_preimage(spec, root, pg):
    doc = load_fence(root) or {}
    preimage = dict(doc.get("orig_managed_db_acl") or {})
    if preimage:
        missing = [db for db in spec["managed_dbs"] if db not in preimage or preimage[db] in (None, "")]
        if missing:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "ACL preimage is incomplete")
        return preimage
    for db in spec["managed_dbs"]:
        if db in getattr(pg, "revoked", ()):
            raise UpdateError("UPDATE_PRECHECK_FAILED", "ACL preimage is missing")
    captured = capture_preimage(pg, spec["managed_dbs"])
    preimage = dict(captured.get("orig_managed_db_acl") or {})
    missing = [db for db in spec["managed_dbs"] if db not in preimage or preimage[db] in (None, "")]
    if missing:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "ACL preimage is incomplete")
    return preimage


def _commit_evidence(spec, document, fence):
    commit = dict((fence or {}).get("writes_open_commit") or {})
    if not commit:
        return False
    if document.get("project") != spec["project"] or commit.get("project") != spec["project"]:
        return False
    if commit.get("tx_id") != spec["tx_id"] or document.get("writes_open_tx") != spec["tx_id"]:
        return False
    if int(document.get("generation") or 0) != int(commit.get("generation") or -1):
        return False
    expected = dict(commit.get("pinned_ids") or {})
    actual = _pin_ids(document.get("pinned_images"))
    if not expected or any(actual.get(name) != image_id for name, image_id in expected.items()):
        return False
    for name, entry in dict(document.get("pinned_images") or {}).items():
        if name in expected and not isinstance(entry, dict):
            return False
    return True


def _fence_owned(spec, fence):
    if not fence:
        return False
    return fence.get("project") in (None, spec["project"]) and fence.get("tx_id") in (None, spec["tx_id"])


def reopen_production_services(spec, root, docker):
    """Start each candidate service and read back image, restart policy, and health."""
    if docker is None:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "docker client is required to reopen production")
    doc = load_fence(root) or {}
    for svc in spec.get("services") or []:
        if not svc.get("existed", True):
            continue
        name = svc["name"]
        candidate = _service_pin_id(spec, svc, candidate=True)
        if not candidate:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "candidate image id is missing for %s" % name)
        policy, was_running, _old = _service_restart_record(spec, doc, svc)
        recreate = getattr(docker, "recreate_service", None)
        if callable(recreate):
            recreate(name, candidate, policy, was_running)
        else:
            container = (getattr(docker, "containers", None) or {}).get(name)
            if container is None:
                raise UpdateError("UPDATE_PRECHECK_FAILED", "service container is missing for %s" % name)
            container["image_id"] = candidate
            container["Image"] = candidate
            container["image"] = candidate
            rc, out, err = docker.run(["update", "--restart=%s" % policy, name])
            if rc != 0:
                raise UpdateError("UPDATE_PRECHECK_FAILED", err or out or "restart policy restore failed")
            if was_running:
                rc, out, err = docker.run(["start", name])
                if rc != 0:
                    raise UpdateError("UPDATE_PRECHECK_FAILED", err or out or "service start failed")
            elif container.get("running"):
                rc, out, err = docker.run(["stop", name])
                if rc != 0:
                    raise UpdateError("UPDATE_PRECHECK_FAILED", err or out or "service stop failed")
        if was_running and callable(getattr(docker, "wait_healthy", None)):
            docker.wait_healthy(name)
        rc, out, err = docker.run(["inspect", name])
        if rc != 0:
            raise UpdateError("UPDATE_PRECHECK_FAILED", err or "service inspect failed for %s" % name)
        try:
            payload = json.loads(out)
        except (TypeError, ValueError) as exc:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "service inspect was not JSON for %s" % name) from exc
        if isinstance(payload, list):
            payload = payload[0] if payload else {}
        if not isinstance(payload, dict):
            raise UpdateError("UPDATE_PRECHECK_FAILED", "service inspect was not an object for %s" % name)
        running = payload.get("running")
        if running is None:
            running = bool((payload.get("State") or {}).get("Running"))
        restart = payload.get("restart_policy")
        if restart is None:
            restart = ((payload.get("HostConfig") or {}).get("RestartPolicy") or {}).get("Name")
        image = payload.get("image_id") or payload.get("Image")
        if bool(running) != bool(was_running):
            raise UpdateError("UPDATE_PRECHECK_FAILED", "service running state drifted for %s" % name)
        if restart != policy:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "service restart policy drifted for %s" % name)
        if image != candidate:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "service image drifted for %s" % name)
        health = ((payload.get("State") or {}).get("Health") or {}).get("Status")
        if was_running and health not in (None, "", "healthy"):
            raise UpdateError("UPDATE_PRECHECK_FAILED", "service health is not ready for %s" % name)
    return True




def _open_production_entry(pg):
    opener = getattr(pg, "open_production_entry", None)
    if callable(opener):
        opener()
        return
    if not getattr(pg, "production_open", False):
        pg.production_opens = int(getattr(pg, "production_opens", 0) or 0) + 1
        pg.production_open = True


def _authority_root():
    deploy_dir = os.environ.get("MEGA2_DEPLOY_DIR") or str(Path.home() / ".mega2")
    project = os.environ.get("MEGA2_PROJECT") or "mega2"
    return Path(deploy_dir) / "secrets" / project, project


def _sql_literal(value):
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, (list, tuple)):
        inner = ",".join('"' + str(item).replace('"', '\\"') + '"' for item in value)
        return "'{" + inner.replace("'", "''") + "}'"
    return "'" + str(value).replace("'", "''") + "'"


def _psql_rowcount_footer(value):
    text = str(value or "").strip()
    if not (text.startswith("(") and text.endswith(")")):
        return False
    parts = text[1:-1].split()
    return len(parts) == 2 and parts[0].isdigit() and parts[1] in {"row", "rows"}


def _coerce_sql_cell(value):
    if value == "t":
        return True
    if value == "f":
        return False
    if isinstance(value, str) and value.isdigit():
        return int(value)
    if (
        isinstance(value, str)
        and value.startswith("{")
        and value.endswith("}")
        and " " not in value
        and "=" not in value
    ):
        body = value[1:-1]
        if not body:
            return []
        return [part.strip().strip('"') for part in body.split(",")]
    return value


def _full_image_id(docker_run, image_id):
    text = str(image_id or "")
    if text.startswith("sha256:") and len(text) == len("sha256:") + 64:
        return text
    if not text:
        return text
    rc, out, err = docker_run("image", "inspect", "--format", "{{.Id}}", text)
    if rc == 0 and (out or "").strip():
        return out.strip()
    return text


def _public_dsn(dsn):
    parts = urlsplit(dsn)
    password = unquote(parts.password or "")
    user = quote(unquote(parts.username or ""), safe="")
    host = parts.hostname or "127.0.0.1"
    host_part = "[%s]" % host if ":" in host else host
    netloc = "%s@%s" % (user, host_part) if user else host_part
    if parts.port:
        netloc += ":%s" % parts.port
    return urlunsplit((parts.scheme or "postgresql", netloc, parts.path, parts.query, parts.fragment)), password


VERIFY_CLONE_LABEL = "mega2.verify-clone"
# These names also steer the docker client itself, so they stay on the argv.
_CLIENT_ENV = frozenset({"PATH", "HOME", "TMPDIR"})


def _docker(argv, *, secrets_env=None, stdin=None, stdout=None, timeout=None):
    """Run the docker CLI. ``secrets_env`` values travel by name, not on the argv."""
    env = os.environ.copy()
    env.update(secrets_env or {})
    try:
        proc = subprocess.run(
            ["docker", *[str(item) for item in argv]],
            stdin=stdin if stdin is not None else subprocess.DEVNULL,
            stdout=stdout if stdout is not None else subprocess.PIPE,
            stderr=subprocess.PIPE, env=env, timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "docker %s timed out" % argv[0]) from exc
    out = (proc.stdout or b"").decode("utf-8", "replace") if stdout is None else ""
    return proc.returncode, out, proc.stderr.decode("utf-8", "replace")


def _docker_ok(argv, message, **kwargs):
    rc, out, err = _docker(argv, **kwargs)
    if rc != 0:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "%s: %s" % (message, (err or out).strip()[-600:]))
    return out


def _env_options(pairs):
    argv = []
    passed = {}
    for item in pairs:
        key, _, value = str(item).partition("=")
        if key in _CLIENT_ENV or key.startswith("DOCKER_"):
            argv += ["--env", "%s=%s" % (key, value)]
        else:
            argv += ["--env", key]
            passed[key] = value
    return argv, passed


def _image_config(image):
    rc, out, _err = _docker(["image", "inspect", "--format", "{{json .Config}}", image])
    try:
        return (json.loads(out) or {}) if rc == 0 else {}
    except ValueError:
        return {}


def _process_options(data, defaults, rewrite=None):
    """Options for env, user and command that the deployment set itself.

    A value equal to the old image default is left out, so the candidate image
    keeps its own default.
    """
    config = data.get("Config") or {}
    inherited = set(defaults.get("Env") or [])
    pairs = [item for item in config.get("Env") or [] if item not in inherited]
    if rewrite:
        pairs = [rewrite(item) for item in pairs]
    argv, passed = _env_options(pairs)
    for key, flag in (("User", "--user"), ("WorkingDir", "--workdir")):
        if config.get(key) and config.get(key) != defaults.get(key):
            argv += [flag, str(config[key])]
    entry = config.get("Entrypoint")
    entry = [entry] if isinstance(entry, str) else list(entry or [])
    command = [str(part) for part in config.get("Cmd") or []]
    if entry and entry != list(defaults.get("Entrypoint") or []):
        argv += ["--entrypoint", str(entry[0])]
        command = [str(part) for part in entry[1:]] + command
    elif command == list(defaults.get("Cmd") or []):
        command = []
    health = config.get("Healthcheck") or {}
    test = health.get("Test") or []
    if test and health != (defaults.get("Healthcheck") or {}):
        if test[0] == "NONE":
            argv.append("--no-healthcheck")
        else:
            joined = test[1] if test[0] == "CMD-SHELL" else " ".join(shlex.quote(part) for part in test[1:])
            argv += ["--health-cmd", joined]
            for key, flag in (("Interval", "--health-interval"), ("Timeout", "--health-timeout"),
                              ("StartPeriod", "--health-start-period")):
                if health.get(key):
                    argv += [flag, "%dms" % (int(health[key]) // 1000000)]
            if health.get("Retries"):
                argv += ["--health-retries", str(health["Retries"])]
    return argv, passed, command


def _mount_options(data, isolated=False):
    argv = []
    for mount in data.get("Mounts") or []:
        dest = mount.get("Destination") if isinstance(mount, dict) else None
        if not dest:
            continue
        if mount.get("Type") == "volume":
            source = None if isolated else mount.get("Name")
        else:
            source = mount.get("Source")
        if not source:
            if isolated:
                argv += ["--volume", dest]
            continue
        argv += ["--volume", "%s:%s%s" % (source, dest, ":ro" if isolated or mount.get("RW") is False else "")]
    for dest, options in ((data.get("HostConfig") or {}).get("Tmpfs") or {}).items():
        argv += ["--tmpfs", dest + (":" + options if options else "")]
    return argv


def _network_options(data):
    """The primary network with its aliases and published ports, then the other networks."""
    host = data.get("HostConfig") or {}
    mode = str(host.get("NetworkMode") or "")
    networks = (data.get("NetworkSettings") or {}).get("Networks") or {}
    short = str(data.get("Id") or "")[:12]
    argv = []
    extra = []

    def aliases(entry):
        return [name for name in (entry or {}).get("Aliases") or [] if name != short]

    if mode and mode not in ("default", "bridge"):
        argv += ["--network", mode]
        for alias in aliases(networks.get(mode)):
            argv += ["--network-alias", alias]
    for name, entry in networks.items():
        if name not in (mode, "bridge"):
            extra.append((name, aliases(entry)))
    for port, bindings in (host.get("PortBindings") or {}).items():
        for binding in bindings or []:
            address = binding.get("HostIp") or ""
            address = "[%s]" % address if ":" in address else address
            argv += ["--publish", "%s%s:%s" % (address + ":" if address else "", binding.get("HostPort") or "", port)]
    for item in host.get("ExtraHosts") or []:
        argv += ["--add-host", str(item)]
    return argv, extra


# The old container keeps its definition under this name until the new one is complete.
REPLACED_SUFFIX = "-mega2-replaced"


def _without_unfinished(rows):
    """Container ids of one service, from ``[id, name]`` rows.

    While a replaced container exists, the new one may lack networks and was
    never started. The old one is then the only complete definition.
    """
    kept = [row for row in rows if row[1].endswith(REPLACED_SUFFIX)] or rows
    return [row[0] for row in kept]


class _CliDocker:
    def __init__(self, project, client=None):
        self.project = project
        self.calls = []
        self.tags = {}
        self.containers = {}
        self.help_images = {}
        self._client = client if client is not None else _manifest().DockerClient()
        self.refresh_tags()
        self.refresh_containers()

    def refresh_tags(self):
        rc, out, err = self._client.run("image", "ls", "--no-trunc", "--format", "{{.Repository}}:{{.Tag}} {{.ID}}")
        if rc != 0:
            self.tags = None
            raise UpdateError("UPDATE_PRECHECK_FAILED", err or out or "image inventory is unavailable")
        found = {}
        for line in (out or "").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] != "<none>:<none>":
                found[parts[0]] = _full_image_id(self._client.run, parts[1])
        self.tags = found
        return self.tags

    def _service_ids(self, service):
        rc, out, err = self._client.run(
            "ps", "-a", "--no-trunc",
            "--filter", "label=com.docker.compose.project=%s" % self.project,
            "--filter", "label=com.docker.compose.service=%s" % service,
            "--format", "{{.ID}} {{.Names}}",
        )
        if rc != 0:
            raise UpdateError("UPDATE_PRECHECK_FAILED", err or out or "container inventory is unavailable")
        return _without_unfinished([line.split() for line in (out or "").splitlines() if len(line.split()) >= 2])

    def _service_id(self, service):
        ids = self._service_ids(service)
        if not ids:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "no container owns service %s in project %s" % (service, self.project))
        if len(ids) != 1:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "service %s is owned by more than one container" % service)
        return ids[0]

    def _helper_rows(self):
        rc, out, err = self._client.run(
            "ps", "-a",
            "--filter", "label=mega2.project=%s" % self.project,
            "--filter", "label=mega2.stage-b",
            "--format", "{{.ID}}\t{{.Names}}\t{{.Label \"mega2.stage-b\"}}",
        )
        if rc != 0:
            raise UpdateError("UPDATE_PRECHECK_FAILED", err or out or "stage B helper inventory is unavailable")
        rows = []
        for line in (out or "").splitlines():
            cols = line.split("\t")
            if len(cols) < 3:
                continue
            ref, name, tx_id = cols[0].strip(), cols[1].strip(), cols[2].strip()
            if ref and name and tx_id:
                rows.append((name, ref))
        return rows

    def _owned_container_id(self, name):
        ids = self._service_ids(name)
        if len(ids) > 1:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "service %s is owned by more than one container" % name)
        if len(ids) == 1:
            return ids[0]
        helpers = [ref for helper, ref in self._helper_rows() if helper == name]
        if len(helpers) > 1:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "helper %s is owned by more than one container" % name)
        if len(helpers) == 1:
            return helpers[0]
        data = self._raw_inspect(name)
        if not isinstance(data, dict):
            return None
        labels = ((data.get("Config") or {}).get("Labels") or {})
        compose_project = labels.get("com.docker.compose.project")
        helper_project = labels.get("mega2.project")
        authority_project = labels.get("com.mega2.project")
        if compose_project and compose_project != self.project:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "container %s belongs to another project" % name)
        if helper_project and helper_project != self.project:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "container %s belongs to another project" % name)
        if authority_project and authority_project != self.project:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "container %s belongs to another project" % name)
        if (
            compose_project == self.project
            or helper_project == self.project
            or authority_project == self.project
        ):
            return data.get("Id") or name
        raise UpdateError("UPDATE_PRECHECK_FAILED", "container %s is not owned by project %s" % (name, self.project))

    def _container_ref(self, name):
        ref = self._owned_container_id(name)
        if ref:
            return ref
        return name

    def refresh_containers(self):
        found = {}
        rc, out, err = self._client.run(
            "ps", "-a",
            "--filter", "label=com.docker.compose.project=%s" % self.project,
            "--format", "{{.ID}} {{.Label \"com.docker.compose.service\"}} {{.Names}}",
        )
        if rc != 0:
            raise UpdateError("UPDATE_PRECHECK_FAILED", err or out or "container inventory is unavailable")
        rows = []
        for line in (out or "").splitlines():
            parts = line.split()
            if len(parts) >= 3:
                rows.append((parts[1], [parts[0], parts[2]]))
        seen = {}
        for service, row in rows:
            seen.setdefault(service, []).append(row)
        for service, found_rows in seen.items():
            refs = _without_unfinished(found_rows)
            if len(refs) != 1:
                raise UpdateError("UPDATE_PRECHECK_FAILED", "service %s is owned by more than one container" % service)
            payload = self._inspect_payload(refs[0])
            if payload:
                payload["name"] = service
                found[service] = payload
        for name, ref in self._helper_rows():
            if name in found:
                raise UpdateError("UPDATE_PRECHECK_FAILED", "helper name %s collides with a project service" % name)
            payload = self._inspect_payload(ref)
            if payload:
                payload["name"] = name
                found[name] = payload
        self.containers = found
        return self.containers

    def _raw_inspect(self, ref):
        rc, out, err = self._client.run("inspect", ref)
        if rc != 0:
            return None
        try:
            data = json.loads(out)
        except (TypeError, ValueError):
            return None
        if isinstance(data, list):
            data = data[0] if data else None
        return data if isinstance(data, dict) else None

    def _inspect_payload(self, name):
        data = self._raw_inspect(name)
        if not isinstance(data, dict):
            return None
        state = data.get("State") or {}
        host = data.get("HostConfig") or {}
        restart = ((host.get("RestartPolicy") or {}).get("Name")) or "no"
        image_id = data.get("Image") or ""
        data["id"] = data.get("Id") or ""
        data["image"] = ((data.get("Config") or {}).get("Image")) or image_id
        data["running"] = bool(state.get("Running"))
        data["restart_policy"] = restart
        data["state"] = state.get("Status") or ("running" if data["running"] else "exited")
        data["status"] = state.get("Status") or ("running" if data["running"] else "exited")
        data["image_id"] = image_id
        data["Image"] = image_id
        data["restart_count"] = data.get("RestartCount") or 0
        data["exit_code"] = state.get("ExitCode") or 0
        data["started_at"] = state.get("StartedAt") or ""
        return data

    def has_image(self, image_id):
        rc, out, err = self._client.run("image", "inspect", image_id)
        return rc == 0

    def _ran(self, message, *argv):
        rc, out, err = self._client.run(*argv)
        if rc != 0:
            raise UpdateError("UPDATE_PRECHECK_FAILED", err or out or message)

    def _replace_container(self, ref, data, name, image_id, restart_policy):
        """Create the new container before the old one goes. Repeatable at any point."""
        labels = (data.get("Config") or {}).get("Labels") or {}
        process, passed, command = _process_options(data, _image_config(data.get("Image") or ""))
        network, extra_networks = _network_options(data)
        argv = ["create", "--name", name, "--restart", restart_policy or "no"]
        for key, value in labels.items():
            argv += ["--label", "%s=%s" % (key, value)]
        argv += process + network + _mount_options(data) + [image_id] + command
        old_name = name + REPLACED_SUFFIX
        if str(data.get("Name") or "").lstrip("/") != old_name:
            self._ran("service stop before recreate failed", "stop", ref)
            self._ran("service rename before recreate failed", "rename", ref, old_name)
        else:
            self._remove_unfinished(name, labels)
        rc, out, err = _docker(argv, secrets_env=passed)
        if rc != 0:
            raise UpdateError("UPDATE_PRECHECK_FAILED", err or out or "service recreate failed")
        for network_name, aliases in extra_networks:
            connect = ["network", "connect"]
            for alias in aliases:
                connect += ["--alias", alias]
            _docker_ok(connect + [network_name, name], "service network is not attached")
        self._ran("service remove after recreate failed", "rm", ref)
        return (self._raw_inspect(name) or {}).get("Id") or name

    def _remove_unfinished(self, name, labels):
        """Remove the new container of an interrupted replacement, if it is really that."""
        data = self._raw_inspect(name)
        if data is None:
            return
        own = (data.get("Config") or {}).get("Labels") or {}
        keys = ("com.docker.compose.project", "com.docker.compose.service")
        started = str((data.get("State") or {}).get("Status") or "") != "created"
        if started or any(own.get(key) != labels.get(key) for key in keys):
            raise UpdateError("UPDATE_PRECHECK_FAILED", "container %s is not an unfinished replacement" % name)
        self._ran("unfinished replacement was not removed", "rm", data["Id"])

    def recreate_service(self, service, image_id, restart_policy, start):
        ref = self._service_id(service)
        data = self._raw_inspect(ref)
        if not isinstance(data, dict):
            raise UpdateError("UPDATE_PRECHECK_FAILED", "cannot inspect service %s before recreate" % service)
        current = data.get("Image") or ""
        name = str(data.get("Name") or "").lstrip("/")
        if current != image_id or name.endswith(REPLACED_SUFFIX):
            ref = self._replace_container(ref, data, name.removesuffix(REPLACED_SUFFIX), image_id, restart_policy)
        rc, out, err = self._client.run("update", "--restart=%s" % (restart_policy or "no"), ref)
        if rc != 0:
            raise UpdateError("UPDATE_PRECHECK_FAILED", err or out or "restart policy restore failed")
        live = self._raw_inspect(ref) or {}
        running = bool((live.get("State") or {}).get("Running"))
        if start and not running:
            rc, out, err = self._client.run("start", ref)
            if rc != 0:
                raise UpdateError("UPDATE_PRECHECK_FAILED", err or out or "service start failed")
        elif not start and running:
            rc, out, err = self._client.run("stop", ref)
            if rc != 0:
                raise UpdateError("UPDATE_PRECHECK_FAILED", err or out or "service stop failed")
        self.refresh_containers()
        self.refresh_tags()

    def wait_healthy(self, service, attempts=360):
        """Wait while Docker reports the first health checks as pending."""
        ref = self._service_id(service)
        for _ in range(attempts):
            state = (self._raw_inspect(ref) or {}).get("State") or {}
            if (state.get("Health") or {}).get("Status") != "starting":
                return
            time.sleep(0.5)
        raise UpdateError("UPDATE_PRECHECK_FAILED", "service health is not ready for %s" % service)

    def _ps_inventory(self, parts):
        fmt = ""
        if "--format" in parts and parts.index("--format") + 1 < len(parts):
            fmt = parts[parts.index("--format") + 1]
        rc, out, err = self._client.run(
            "ps", "-a",
            "--format", "{{.Names}}\t{{.Label \"com.docker.compose.project\"}}\t{{.Label \"com.docker.compose.service\"}}",
        )
        if rc != 0:
            return rc, out, err
        lines = []
        for line in (out or "").splitlines():
            cols = line.split("\t")
            if len(cols) < 3:
                continue
            docker_name, project_label, service = cols[0].strip(), cols[1].strip(), cols[2].strip()
            if project_label != self.project or not service:
                continue
            shown = service
            if "Names" in fmt and "com.docker.compose.project" in fmt:
                lines.append("%s\t%s" % (shown, project_label))
            else:
                lines.append(shown)
        return 0, ("\n".join(lines) + ("\n" if lines else "")), ""

    def run(self, argv=None, *extra):
        if argv is None:
            parts = list(extra)
        elif isinstance(argv, (list, tuple)):
            parts = list(argv) + list(extra)
        else:
            parts = [argv] + list(extra)
        parts = [str(part) for part in parts]
        self.calls.append(parts)
        if parts and parts[0] == "--help":
            label = parts[1] if len(parts) > 1 else "old"
            image = self.help_images.get(label)
            if not image:
                return 1, "", "help image is missing for %s" % label
            rc, out, err = self._client.run("run", "--rm", "--network", "none", image, "--help")
            if rc == 0 and (out or err):
                return rc, out or err, err
            rc, out, err = self._client.run(
                "run", "--rm", "--network", "none", "--entrypoint", "postgres", image, "--help"
            )
            if rc == 0 and (out or err):
                return rc, out or err, err
            return rc, out, err
        if parts and parts[0] == "ps" and "--format" in parts:
            return self._ps_inventory(parts)
        if parts[:2] == ["image", "ls"]:
            result = self._client.run(*parts)
            if result[0] == 0:
                self.refresh_tags()
            return result
        if parts[:2] == ["image", "inspect"] and "--format" not in parts:
            rc, out, err = self._client.run(*parts)
            if rc != 0:
                return rc, out, err
            try:
                payload = json.loads(out)
            except (TypeError, ValueError):
                return 1, "", "image inspect was not JSON"
            if isinstance(payload, list):
                payload = payload[0] if payload else {}
            if not isinstance(payload, dict):
                return 1, "", "image inspect was not an object"
            return 0, json.dumps(payload), ""
        if parts and parts[0] == "inspect":
            name = parts[-1]
            ref = self._owned_container_id(name)
            if not ref:
                return 1, "", "no such container"
            payload = self._inspect_payload(ref)
            if payload is None:
                return 1, "", "no such container"
            self.refresh_containers()
            return 0, json.dumps(payload), ""
        if parts and parts[0] == "exec" and len(parts) >= 2:
            parts = list(parts)
            parts[1] = self._container_ref(parts[1])
        if parts and parts[0] in {"update", "stop", "start", "rm"} and len(parts) >= 2:
            parts = list(parts)
            parts[-1] = self._container_ref(parts[-1])
        if parts[:2] in (["network", "connect"], ["network", "disconnect"]):
            parts = [*parts[:-1], self._container_ref(parts[-1])]
        result = self._client.run(*parts)
        if parts and parts[0] in {"network", "tag", "rmi", "pull", "update", "stop", "start", "rm", "run", "create"}:
            self.refresh_tags()
            self.refresh_containers()
        return result


FIND_TABLE_SQL = (
    "SELECT n.nspname FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
    "WHERE c.relname = %s AND c.relkind IN ('r', 'p') AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'"
)
OUTBOX_SQL = "SELECT count(*), COALESCE(md5(string_agg(t::text, chr(10) ORDER BY t::text)), 'empty') FROM %s t"
OWNERS_SQL = """WITH kept AS (
 SELECT oid FROM pg_catalog.pg_namespace WHERE nspname ~ '^pg_' OR nspname = 'information_schema'
), member AS (SELECT classid, objid FROM pg_catalog.pg_depend WHERE deptype = 'e')
SELECT DISTINCT pg_get_userbyid(o.owner)::text FROM (
 SELECT c.relowner AS owner FROM pg_catalog.pg_class c WHERE c.relnamespace NOT IN (SELECT oid FROM kept)
  AND ('pg_class'::regclass, c.oid) NOT IN (SELECT classid, objid FROM member)
 UNION SELECT p.proowner FROM pg_catalog.pg_proc p WHERE p.pronamespace NOT IN (SELECT oid FROM kept)
  AND ('pg_proc'::regclass, p.oid) NOT IN (SELECT classid, objid FROM member)
 UNION SELECT n.nspowner FROM pg_catalog.pg_namespace n
  WHERE n.oid NOT IN (SELECT oid FROM kept) AND n.nspname <> 'public'
) o ORDER BY 1"""
# PostgreSQL 16 keeps INHERIT and SET per grant. Before that the role decides.
OWNER_RIGHTS_SQL = (
    "SELECT r.rolname::text AS owner, pg_has_role(current_user, r.oid, 'USAGE') AND pg_has_role(current_user, r.oid, 'SET') AS direct, "
    "m.oid IS NOT NULL AS own_grant, m.inherit_option, m.set_option FROM pg_catalog.pg_roles r "
    "JOIN pg_catalog.pg_roles me ON me.rolname = current_user "
    "LEFT JOIN pg_catalog.pg_auth_members m ON m.roleid = r.oid AND m.member = me.oid AND m.grantor = me.oid "
    "WHERE r.rolname = ANY(%s) ORDER BY 1"
)
OWNER_RIGHTS_LEGACY_SQL = (
    "SELECT r.rolname::text AS owner, pg_has_role(current_user, r.oid, 'USAGE') AS direct "
    "FROM pg_catalog.pg_roles r WHERE r.rolname = ANY(%s) ORDER BY 1"
)
# Extension members stay with their extension. The public schema itself stays,
# because a new one would lose its built-in privileges.
CLEAR_DATABASE_SQL = r"""
SET client_min_messages = warning;
DO $mega2$
DECLARE item record;
BEGIN
  FOR item IN SELECT n.nspname AS name FROM pg_catalog.pg_namespace n
    WHERE n.nspname !~ '^pg_' AND n.nspname NOT IN ('information_schema', 'public') LOOP
    EXECUTE format('DROP SCHEMA %I CASCADE', item.name);
  END LOOP;
  FOR item IN SELECT c.relname AS name, CASE c.relkind WHEN 'v' THEN 'VIEW' WHEN 'm' THEN 'MATERIALIZED VIEW'
      WHEN 'S' THEN 'SEQUENCE' WHEN 'f' THEN 'FOREIGN TABLE' ELSE 'TABLE' END AS kind
    FROM pg_catalog.pg_class c WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r','p','v','m','S','f')
      AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_depend d WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e')
    ORDER BY c.relkind = 'S' LOOP
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_class c WHERE c.relnamespace = 'public'::regnamespace AND c.relname = item.name) THEN
      EXECUTE format('DROP %s public.%I CASCADE', item.kind, item.name);
    END IF;
  END LOOP;
  FOR item IN SELECT p.oid AS id, p.oid::regprocedure::text AS name FROM pg_catalog.pg_proc p
    WHERE p.pronamespace = 'public'::regnamespace
      AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_depend d WHERE d.classid = 'pg_proc'::regclass AND d.objid = p.oid AND d.deptype = 'e') LOOP
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_proc WHERE oid = item.id) THEN
      EXECUTE 'DROP ROUTINE ' || item.name || ' CASCADE';
    END IF;
  END LOOP;
  FOR item IN SELECT t.typname AS name FROM pg_catalog.pg_type t
    LEFT JOIN pg_catalog.pg_class c ON c.oid = t.typrelid
    WHERE t.typnamespace = 'public'::regnamespace AND (t.typtype IN ('e','d','r') OR c.relkind = 'c')
      AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_depend d WHERE d.classid = 'pg_type'::regclass AND d.objid = t.oid AND d.deptype = 'e') LOOP
    EXECUTE format('DROP TYPE IF EXISTS public.%I CASCADE', item.name);
  END LOOP;
END
$mega2$;
RESET client_min_messages;
"""


def rows_value(rows):
    return rows[0][0] if rows and rows[0] else None


class _DsnSession:
    def __init__(self, pg, dsn):
        self._pg = pg
        self._dsn = dsn

    def query(self, sql, params=None):
        return self._pg._psql(sql, params, dsn=self._dsn)


class _LiveClone:
    """Isolated copy of the deployment for one candidate run.

    The copied PostgreSQL loads the dumps first. Only then does it join the
    internal network, where the candidate runs. That network has no route out,
    so the candidate cannot reach production or send a webhook.
    """

    DEPENDENCIES = ("redis", "rustfs", "rustfs-init")

    def __init__(self, pg, spec, docker):
        self._pg = pg
        self._spec = spec
        self._docker = docker
        self._name = "%s-verify-clone-%s" % (spec["project"], secrets.token_hex(4))
        self._labels = ["--label", "mega2.project=%s" % spec["project"],
                        "--label", "%s=%s" % (VERIFY_CLONE_LABEL, spec["tx_id"])]
        self._mega = spec.get("mega2_database") or spec["managed_dbs"][0]
        self._web = spec.get("megaui_database") or spec["managed_dbs"][-1]
        try:
            self._load()
            table = self._table(self._mega, "mst2_metadata_namespace")
            self.physical_binding = bool(table and self._sql(self._mega, "SELECT count(*) FROM %s" % table) != "0")
        except BaseException:
            self.close()
            raise

    def _load(self):
        pg = self._name + "-pg"
        _docker_ok(["network", "create", "--internal", *self._labels, self._name], "clone network is not created")
        _docker_ok(["run", "-d", "--name", pg, *self._labels, "-e", "POSTGRES_HOST_AUTH_METHOD=trust",
                    self._pg.tool_image()], "clone PostgreSQL did not start")
        for _ in range(240):
            if _docker(["exec", pg, "psql", "-h", "127.0.0.1", "-U", "postgres", "-c", "SELECT 1"])[0] == 0:
                break
            time.sleep(0.25)
        else:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "clone PostgreSQL is not ready")
        # The bootstrap role already exists, so the role script may report it.
        self._copy("postgres", ["pg_dumpall", "--roles-only", "--no-role-passwords"], stop_on_error=False)
        for db in self._spec["managed_dbs"]:
            self._copy(db, ["pg_dump", "--create"], stop_on_error=True)
        _docker_ok(["network", "connect", "--alias", "postgres", self._name, pg], "clone PostgreSQL has no network")
        _docker_ok(["network", "disconnect", "bridge", pg], "clone PostgreSQL still reaches production")

    def _copy(self, db, dump_argv, *, stop_on_error=True):
        dsn, password = self._pg.tool_dsn(db)
        psql_argv = ["exec", "-i", self._name + "-pg", "psql", "-X", "-q"]
        if stop_on_error:
            psql_argv += ["-v", "ON_ERROR_STOP=1"]
        psql_argv += ["-U", "postgres", "-d", "postgres"]
        with tempfile.TemporaryFile() as sql_buf:
            _docker_ok(
                ["exec", "-e", "PGPASSWORD", self._pg._tools(), *dump_argv, "-d", dsn],
                "clone dump of %s failed" % db,
                secrets_env={"PGPASSWORD": password},
                stdout=sql_buf,
            )
            sql_buf.seek(0)
            _docker_ok(psql_argv, "clone restore of %s failed" % db, stdin=sql_buf)

    def _sql(self, db, sql):
        return _docker_ok(["exec", self._name + "-pg", "psql", "-X", "-At", "-U", "postgres", "-d", db, "-c", sql],
                          "clone query failed").strip()

    def _table(self, db, name):
        schemas = self._sql(db, FIND_TABLE_SQL.replace("%s", _sql_literal(name), 1)).splitlines()
        if len(schemas) > 1:
            raise UpdateError("INIT_EVIDENCE_AMBIGUOUS", "%s exists in more than one schema" % name)
        return "%s.%s" % (quote_ident(schemas[0]), quote_ident(name)) if schemas else None

    def _rows_digest(self, db, name, drop_times=False):
        table = self._table(db, name)
        if table is None:
            return None
        lines = self._sql(db, "SELECT to_jsonb(t)::text FROM %s t" % table).splitlines()
        if drop_times:
            # Start-up touches timestamps. They are not migration evidence.
            lines = [json.dumps({key: value for key, value in json.loads(line).items() if not key.endswith("_at")},
                                sort_keys=True) for line in lines]
        return hashlib.sha256("\n".join(sorted(lines)).encode("utf-8")).hexdigest()

    def _schema_digest(self, db):
        text = _docker_ok(["exec", self._name + "-pg", "pg_dump", "--schema-only", "-U", "postgres", "-d", db],
                          "clone schema dump failed")
        lines = [line for line in text.splitlines() if not line.startswith(("\\restrict ", "\\unrestrict "))]
        return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()

    def evidence(self, name):
        if name == "seaql_migrations":
            applied = self._rows_digest(self._mega, name)
            return applied and "%s:%s" % (applied, self._schema_digest(self._mega))
        if name == "queue_control":
            return self._rows_digest(self._mega, name, drop_times=True) or "absent"
        if name == "qualified_metadata_family":
            return self._rows_digest(self._mega, "mst2_metadata_family_identity", drop_times=True) or "absent"
        applied = self._rows_digest(self._web, "__drizzle_migrations", drop_times=True) or "absent"
        return "%s:%s" % (applied, self._schema_digest(self._web))

    def outbox(self):
        table = self._table(self._mega, "cl_webhook_outbox")
        return self._sql(self._mega, OUTBOX_SQL % table) if table else "absent"

    def _rewrite(self, item):
        key, sep, value = str(item).partition("=")
        if not value.startswith(("postgres://", "postgresql://")):
            return item
        parts = urlsplit(rewrite_dsn_host(value, "postgres:5432"))
        query = [(name, text) for name, text in parse_qsl(parts.query, keep_blank_values=True) if not name.startswith("ssl")]
        return key + sep + urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query, quote_via=quote), ""))

    def _run(self, service, image, command=None, detach=True):
        data = self._docker.containers.get(service)
        if service == "website-db-init":
            data = self._spec.get("website_service")
        if not data:
            raise UpdateError("INIT_EVIDENCE_AMBIGUOUS", "deployed service %s is missing" % service)
        options, passed, deployed = _process_options(data, _image_config(data["image_id"]), self._rewrite)
        name = "%s-%s" % (self._name, service)
        argv = ["run", "-d", "--name", name, *self._labels, "--network", self._name, "--network-alias", service,
                *options, *_mount_options(data, isolated=True), image, *(deployed if command is None else command)]
        _docker_ok(argv, "clone of %s did not start" % service, secrets_env=passed)
        if not detach:
            code = _docker_ok(["wait", name], "clone of %s did not finish" % service, timeout=900).strip()
            if code != "0":
                raise UpdateError("INIT_EVIDENCE_AMBIGUOUS", "clone of %s exited with %s: %s" % (service, code, self._logs(name)))
        return name

    def _logs(self, name):
        _rc, out, err = _docker(["logs", "--tail", "20", name])
        return (out + err).strip()[-600:]

    def _candidate(self, service):
        svc = next((item for item in self._spec["services"] if item["name"] == service), None)
        if svc is None:
            raise UpdateError("INIT_EVIDENCE_AMBIGUOUS", "deployed service %s is missing" % service)
        return svc.get("candidate_image_id") or svc.get("image_id")

    def run_website_init(self):
        self._run("website-db-init", self._candidate("website-db-init"),
                  command=self._spec.get("website_init_command"), detach=False)

    def start_candidate(self):
        for service in self.DEPENDENCIES:
            if service in self._docker.containers:
                self._run(service, self._docker.containers[service]["image_id"], detach=service != "rustfs-init")
        name = self._run("mega2", self._candidate("mega2"))
        stable = None
        repeats = 0
        for _ in range(240):
            state = json.loads(_docker_ok(["inspect", "--format", "{{json .State}}", name], "clone candidate is gone"))
            health = (state.get("Health") or {}).get("Status")
            if not state.get("Running") or health == "unhealthy":
                raise UpdateError("INIT_EVIDENCE_AMBIGUOUS", "candidate failed on the clone: %s" % self._logs(name))
            if health == "healthy":
                return
            if health is None:
                # Without a health check, wait until the evidence stops changing.
                sample = tuple(self.evidence(item) for item in EVIDENCE_CLASSES)
                repeats = repeats + 1 if sample == stable else 0
                stable = sample
                if repeats >= 5:
                    return
            time.sleep(1)
        raise UpdateError("INIT_EVIDENCE_AMBIGUOUS", "candidate did not become ready on the clone")

    def close(self):
        sweep_verify_clones(self._spec["project"], self._name)


def sweep_verify_clones(project, name=None):
    """Remove clone containers and networks of this project, also after a crash."""
    filters = ["--filter", "label=mega2.project=%s" % project, "--filter", "label=%s" % VERIFY_CLONE_LABEL]
    prefix = name or "%s-verify-clone-" % project
    for kind, listing, removal in (
        ("container", ["ps", "-a", "--format", "{{.Names}}"], ["rm", "-fv"]),
        ("network", ["network", "ls", "--format", "{{.Name}}"], ["network", "rm"]),
    ):
        for item in _docker_ok(listing + filters, "clone inventory failed").split():
            if item.startswith(prefix) or name is None and item.startswith("mega2-upd-"):
                _docker_ok(removal + [item], "clone %s was not removed" % kind)


class _CliPg:
    def __init__(self, dsn, spec=None, isolated=None):
        self.dsn = dsn
        self.spec = spec or {}
        self.queries = []
        self.grants = []
        self.revokes = []
        self.revoked = set()
        self.datacl = {}
        self.writers = []
        self.outbox = []
        self._role_dsns = dict(self.spec.get("role_dsns") or {})
        self._controller = dsn_user(dsn)
        self._role_dsns[self._controller] = dsn
        self._tools_name = None
        self._host_net = None
        # Container name of the bundled server while no network reaches it.
        self._inside = isolated
        self.production_open = False
        self.production_opens = 0
        self.production_restores = 0
        self.host_15433 = isolated is None
        self.rustfs_writable = True
        self.catalog_empty = False
        self.connected_roles = [self._controller]
        self.current_db = None
        self.query_database = None
        self.current_role = self._controller
        self._client_name = None
        self._sessions = {}
        self._begin_sql = None
        self._ensure_psql_client()
        self._wait_ready()
        self.refresh_state()

    def wait_ready(self):
        self._wait_ready()

    def leave_isolation(self):
        """Reach the server through its published address again."""
        if self._inside is None:
            return
        self._inside = None
        self.host_15433 = True
        self._ensure_psql_client()
        self._wait_ready()

    def _require_closed_port(self):
        """Prove from the host that the published PostgreSQL address is gone."""
        target = parse_pg_dsn(self.dsn)
        for attempt in range(40):
            try:
                with socket.create_connection((target["host"], target["port"]), timeout=2):
                    pass
            except OSError:
                return
            time.sleep(0.25)
        raise UpdateError("UPDATE_PRECHECK_FAILED", "host port %d still accepts connections" % target["port"])

    def use_controller(self, database=None):
        """Leave the role checks and return to the administrator session."""
        self.use(database or self._business_db(), self._controller)

    def migrator_connect(self, dsn):
        """A read session that logs in with exactly this DSN."""
        return _DsnSession(self, dsn)

    def connect_privilege(self, role, db):
        return self.can_connect(role, db)

    def _acl_roles(self, db):
        return set(_acl_connect_holders(_live_acl(self, db)))

    @property
    def postgres_acl(self):
        return _live_acl(self, "postgres")

    def outbox_fingerprint(self):
        database = self.spec.get("mega2_database") or self._business_db()
        table = self._table(database, "cl_webhook_outbox")
        if table is None:
            return {"count": 0, "sha256": "absent"}
        rows = self._psql(OUTBOX_SQL % table, database=database)
        return {"count": rows[0][0], "sha256": str(rows[0][1])}

    def _table(self, database, name):
        rows = self._psql(FIND_TABLE_SQL, [name], database=database)
        if len(rows) > 1:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "%s exists in more than one schema" % name)
        return "%s.%s" % (quote_ident(str(rows[0][0])), quote_ident(name)) if rows else None

    def _script(self, database, text):
        """Run one psql script in one session."""
        command, env = self._client_command(self._dsn_for(database), interactive=True)
        proc = subprocess.run(command, input=text, capture_output=True, text=True, env=env)
        if proc.returncode != 0:
            raise UpdateError("UPDATE_PRECHECK_FAILED", (proc.stderr or proc.stdout or "psql failed").strip())
        return [row[0] for row in self._parse_psql(proc.stdout.replace("\n", "\x1e"))]

    def probe_database_writable(self, db):
        """Write in database B, read the change, and roll all of it back."""
        rights = self._psql(
            "SELECT CASE WHEN has_schema_privilege('public', 'CREATE') THEN 'public' "
            "WHEN has_database_privilege(current_database(), 'TEMP') THEN 'pg_temp' ELSE '' END", database=db)
        if not rows_value(rights):
            raise UpdateError("UPDATE_PRECHECK_FAILED", "database B grants no write privilege to the controller")
        table = "%s.%s" % (rows_value(rights), quote_ident("mega2_update_probe_" + secrets.token_hex(6)))
        values = self._script(db, """
\\set QUIET 1
BEGIN;
CREATE TABLE {t} (value text);
INSERT INTO {t} VALUES ('before');
SELECT value FROM {t};
SAVEPOINT probe;
UPDATE {t} SET value = 'during';
SELECT value FROM {t};
ROLLBACK TO SAVEPOINT probe;
SELECT value FROM {t};
ROLLBACK;
SELECT COALESCE(to_regclass({l})::text, 'gone');
SELECT 'db:' || current_database();
""".format(t=table, l=_sql_literal(table)))
        if len(values) != 5:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "database B probe returned no evidence")
        return {"before": values[0], "during": values[1], "after": values[2],
                "residue": None if values[3] == "gone" else values[3], "database": str(values[4])[3:]}

    def tool_image(self):
        """PostgreSQL client tools with the major version of the server."""
        override = os.environ.get("MEGA2_UPDATE_PG_CLIENT_IMAGE")
        if override:
            return override
        if self.spec.get("pg_image"):
            return self.spec["pg_image"]
        return "postgres:%d" % (int(rows_value(self._psql("SHOW server_version_num"))) // 10000)

    def _use_host_network(self, dsn=None, *, image=None):
        """True on native Linux dockerd where --network host reaches host loopback."""
        target = dsn or self.dsn
        if not sys.platform.startswith("linux") or not _host_loopback(target):
            return False
        cached = getattr(self, "_host_net", None)
        if cached is None:
            if getattr(self, "_inside", None) is not None:
                return False
            parts = urlsplit(str(target))
            probe_host = "::1" if parts.hostname == "::1" else "127.0.0.1"
            probe_port = str(parts.port or 5432)
            rc, _out, _err = _docker([
                "run", "--rm", "--network", "host",
                image or self._client_image(),
                "pg_isready", "-t", "2", "-h", probe_host, "-p", probe_port,
            ], timeout=15)
            self._host_net = (rc == 0)
            cached = self._host_net
        return bool(cached)

    def _tools(self):
        if self._inside:
            return self._inside
        if self._tools_name is None:
            name = "mega2-upd-tools-" + secrets.token_hex(4)
            image = self.tool_image()
            net_args = ["--network", "host"] if self._use_host_network(self.dsn, image=image) else []
            _docker_ok(["run", "-d", "--name", name, *net_args, "--entrypoint", "sleep",
                        "--label", "mega2.project=%s" % self.spec.get("project"),
                        "--label", "%s=tools" % VERIFY_CLONE_LABEL, image, "86400"],
                       "PostgreSQL tools did not start")
            self._tools_name = name
        return self._tools_name

    def tool_dsn(self, database):
        """Administrator DSN as seen from a container, with its password apart."""
        public, password = _public_dsn(self.dsn_for_role(self.spec.get("export_role") or self._controller, database))
        return self._tools_dsn(public), password

    def _tools_dsn(self, public):
        """The server address as seen from the container of :meth:`_tools`."""
        if self._inside:
            return rewrite_dsn_host(public, "127.0.0.1:5432")
        return _container_dsn(public, host_network=self._use_host_network(public))

    def dump_database(self, db, path):
        dsn, password = self.tool_dsn(db)
        with open(path, "wb") as handle:
            _docker_ok(["exec", "-e", "PGPASSWORD", self._tools(), "pg_dump", "--lock-wait-timeout=30s", "-d", dsn],
                       "backup of %s failed" % db, secrets_env={"PGPASSWORD": password}, stdout=handle)

    def _owner_rights(self, db, owners):
        """``(grant, undo)`` statements that let the controller act as each owner.

        The controller may be a member without INHERIT, so that it cannot use a
        business role by accident. The restore takes that right only inside its
        own transaction and gives it back before the commit.
        """
        owners = sorted(set(owners))
        if not owners:
            return [], []
        modern = int(rows_value(self._psql("SHOW server_version_num"))) >= 160000
        rows = self._psql(OWNER_RIGHTS_SQL if modern else OWNER_RIGHTS_LEGACY_SQL, [owners], database=db)
        if [row[0] for row in rows] != owners:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "an object owner of %s is missing" % db)
        grants, undo = [], []
        for row in rows:
            if row[1] is True:
                continue
            if not modern:
                raise UpdateError("UPDATE_PRECHECK_FAILED", "controller cannot restore objects of role %s in %s" % (row[0], db))
            role = quote_ident(row[0])
            grants.append("GRANT %s TO CURRENT_USER WITH INHERIT TRUE, SET TRUE;" % role)
            if row[2] is not True:
                undo.append("REVOKE %s FROM CURRENT_USER GRANTED BY CURRENT_USER;" % role)
            else:
                undo.append("GRANT %s TO CURRENT_USER WITH INHERIT %s, SET %s;" % (role, row[3] is True, row[4] is True))
        return grants, undo

    def prove_restorable(self, db):
        """The restore replaces objects, so the controller must act as each owner."""
        owners = [row[0] for row in self._psql(OWNERS_SQL, database=db)]
        grants, _undo = self._owner_rights(db, owners)
        if grants:
            try:
                self._script(db, "\n".join(["BEGIN;", *grants, "ROLLBACK;"]) + "\n")
            except UpdateError as exc:
                raise UpdateError("UPDATE_PRECHECK_FAILED", "controller cannot restore %s: %s" % (db, exc)) from exc
        return owners

    def restore_database(self, db, path, owners=()):
        """Replace schema and data in one transaction. The database keeps its OID."""
        live = [row[0] for row in self._psql(OWNERS_SQL, database=db)]
        grants, undo = self._owner_rights(db, [*owners, *live])
        public, password = _public_dsn(self.dsn_for_role(self._controller, db))
        with tempfile.TemporaryFile() as script:
            script.write(("\n".join(grants) + CLEAR_DATABASE_SQL).encode("utf-8"))
            with open(path, "rb") as handle:
                shutil.copyfileobj(handle, script)
            script.write(("\n" + "\n".join(undo) + "\n").encode("utf-8"))
            script.seek(0)
            _docker_ok(["exec", "-i", "-e", "PGPASSWORD", self._tools(), "psql", "-X", "-q", "-1",
                        "-v", "ON_ERROR_STOP=1", "-d", self._tools_dsn(public), "-f", "-"],
                       "restore of %s failed" % db, secrets_env={"PGPASSWORD": password}, stdin=script)
        self.production_restores += 1

    def open_verify_clone(self, spec, docker, root):
        return _LiveClone(self, spec, docker)

    def use(self, db, role=None):
        if role and role not in self._role_dsns:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "no connection is configured for role %s" % role)
        self.current_db = db
        self.query_database = db
        if role:
            self.current_role = role

    def _dsn_for(self, database=None):
        return self.dsn_for_role(self.current_role, database)

    def dsn_for_role(self, role, database=None):
        dsn = self._role_dsns[role]
        if not database:
            return dsn
        parts = urlsplit(dsn)
        return urlunsplit((parts.scheme, parts.netloc, "/" + database, parts.query, parts.fragment))

    def writer_count(self, databases, roles):
        rows = self.query(
            "SELECT count(*) FROM pg_catalog.pg_stat_activity WHERE datname = ANY(%s) "
            "AND usename = ANY(%s) AND pid <> pg_backend_pid()", [list(databases), list(roles)]
        )
        if len(rows) != 1 or len(rows[0]) != 1 or type(rows[0][0]) is not int:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "writer count is unavailable")
        return rows[0][0]

    def close_write_barriers(self, docker):
        # Service shutdown closes published ports and the RustFS endpoint.
        # Verify the complete project inventory after draining SQL sessions.
        inventory = docker.refresh_containers()
        inventory = {name: row for name, row in inventory.items() if name != self.spec.get("sql_service")}
        expected = {svc["name"] for svc in self.spec["services"] if svc.get("existed", True)}
        expected.discard(self.spec.get("sql_service"))
        if not expected or set(inventory) != expected or any(
            row.get("running") is not False or row.get("status") != "exited"
            or row.get("restart_policy") != "no" for row in inventory.values()
        ):
            raise UpdateError("UPDATE_PRECHECK_FAILED", "project services are not fenced")
        service = self.spec.get("sql_service")
        if service:
            data = docker.containers.get(service) or {}
            if data.get("restart_policy") != "no" or data.get("running") is not True or _sql_endpoints(docker, service):
                raise UpdateError("UPDATE_PRECHECK_FAILED", "PostgreSQL service is not isolated")
            self._inside = data["Id"]
            self._require_closed_port()
        if published_endpoints(docker):
            raise UpdateError("UPDATE_PRECHECK_FAILED", "a project service still publishes a host port")
        self.host_15433 = False
        self.rustfs_writable = False

    def _business_db(self):
        name = (urlsplit(self.dsn).path or "").lstrip("/")
        return name or None

    def _database_for(self, sql, params):
        return self.query_database

    def _client_command(self, dsn, headers=False, interactive=False):
        public, password = _public_dsn(dsn)
        flags = ["-v", "ON_ERROR_STOP=1", "-A", "-F", "\x1f", "-R", "\x1e"]
        if not headers:
            flags.append("-t")
        if not interactive:
            flags.append("-c")
        psql = shutil.which("psql")
        env = os.environ.copy()
        if password:
            env["PGPASSWORD"] = password
        if self._inside:
            command = ["docker", "exec", *(["-i"] if interactive else []), *(["-e", "PGPASSWORD"] if password else [])]
            return command + [self._inside, "psql", self._tools_dsn(public), *flags], env
        if psql:
            return [psql, public, *flags], env
        use_host_net = self._use_host_network(public)
        client_dsn = _container_dsn(public, host_network=use_host_net)
        if self._client_name:
            command = ["docker", "exec"]
            if interactive:
                command.append("-i")
            if password:
                command += ["-e", "PGPASSWORD"]
            command += [self._client_name, "psql", client_dsn, *flags]
            return command, env
        command = ["docker", "run", "--rm"]
        if use_host_net:
            command += ["--network", "host"]
        if interactive:
            command.append("-i")
        if password:
            command += ["-e", "PGPASSWORD"]
        command += [self._client_image(), "psql", client_dsn, *flags]
        return command, env

    def _sql_head(self, sql):
        text = str(sql or "").strip()
        return text.split(None, 1)[0].upper() if text else ""

    def _close_session(self):
        self._begin_sql = None
        while self._sessions:
            _, (proc, _, reader) = self._sessions.popitem()
            try:
                proc.stdin.close()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            reader.join()
            proc.stdout.close()
            proc.stderr.close()

    def _open_session(self, key, headers):
        dsn = self._dsn_for(key[1])
        command, env = self._client_command(dsn, headers=headers, interactive=True)
        proc = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        errors = []
        reader = threading.Thread(target=lambda: errors.append(proc.stderr.read()), daemon=True)
        reader.start()
        self._sessions[key] = (proc, errors, reader)

    def _session_blob(self, database, rendered):
        proc, errors, reader = self._sessions[database]
        marker = "DL77_SQL_DONE_" + secrets.token_hex(12)
        try:
            proc.stdin.write(rendered.rstrip().rstrip(";") + ";\n\\echo " + marker + "\n")
            proc.stdin.flush()
        except Exception as exc:
            err = "".join(errors).strip()
            self._close_session()
            raise UpdateError("UPDATE_PRECHECK_FAILED", err or str(exc)) from exc
        lines = []
        while True:
            line = proc.stdout.readline()
            if line == "":
                err = "".join(errors).strip()
                self._close_session()
                raise UpdateError("UPDATE_PRECHECK_FAILED", err or "psql session ended")
            if line.rstrip("\r\n") == marker:
                break
            lines.append(line)
        return "".join(lines)

    def _parse_psql(self, blob, headers=False):
        rows = []
        text = blob or ""
        if text.endswith("\x1e"):
            text = text[:-1]
        records = []
        if text:
            for record in text.split("\x1e"):
                if record == "":
                    continue
                if headers and records and records[0] == ["evidence"]:
                    records.append([record.strip()])
                else:
                    records.append([_coerce_sql_cell(cell.strip()) for cell in record.split("\x1f")])
        if records and len(records[-1]) == 1 and _psql_rowcount_footer(records[-1][0]):
            records.pop()
        if headers:
            if not records:
                return []
            names = [str(item) for item in records[0]]
            for record in records[1:]:
                rows.append({names[index]: record[index] if index < len(record) else None for index in range(len(names))})
            return rows
        return records

    def _psql(self, sql, params=None, database=None, headers=False, dsn=None):
        rendered = sql
        for value in list(params or []):
            rendered = rendered.replace("%s", _sql_literal(value), 1)
        head = self._sql_head(rendered)
        if head == "BEGIN":
            if self._begin_sql or "READ ONLY" not in rendered.upper():
                raise UpdateError("UPDATE_PRECHECK_FAILED", "expected a new read-only transaction")
            self._begin_sql = rendered
        if self._begin_sql:
            # A catalog sample spans databases. Keep each read-only transaction
            # alive until the caller releases the whole sample.
            try:
                if head in {"ROLLBACK", "COMMIT"}:
                    for db in list(self._sessions):
                        self._session_blob(db, rendered)
                    self._close_session()
                    return []
                key = (self.current_role, database or self._business_db())
                if key not in self._sessions:
                    self._open_session(key, headers=True)
                    self._session_blob(key, self._begin_sql)
                if head == "BEGIN":
                    return []
                blob = self._session_blob(key, rendered)
                rows = self._parse_psql(blob, headers=True)
                return rows if headers else [list(row.values()) for row in rows]
            except Exception:
                self._close_session()
                raise
        command, env = self._client_command(dsn or self._dsn_for(database), headers=headers)
        command = command + [rendered]
        proc = subprocess.run(command, capture_output=True, text=True, env=env)
        if proc.returncode != 0:
            raise UpdateError("UPDATE_PRECHECK_FAILED", (proc.stderr or proc.stdout or "psql failed").strip())
        return self._parse_psql(proc.stdout or "", headers=headers)

    def _wait_ready(self):
        last = "postgres is not ready"
        for _ in range(40):
            try:
                rows = self._psql("SELECT 1")
                if rows and rows[0] and rows[0][0] in (1, "1"):
                    return
            except UpdateError as exc:
                last = exc.message
            time.sleep(0.25)
        raise UpdateError("UPDATE_PRECHECK_FAILED", last)

    def refresh_state(self):
        databases = list(self.spec.get("managed_dbs") or [])
        unrelated = self.spec.get("unrelated_db")
        if unrelated:
            databases.append(unrelated)
        databases.append("postgres")
        for db in databases:
            try:
                rows = self._psql(
                    "SELECT COALESCE(datacl::text, '') FROM pg_catalog.pg_database WHERE datname = %s" % _sql_literal(db)
                )
            except UpdateError:
                continue
            if rows and rows[0]:
                self.datacl[db] = rows[0][0]
        managed_roles = list(self.spec.get("managed_roles") or [])
        self.revoked = set()
        for db in self.spec.get("apply_order") or []:
            if managed_roles and not self.can_connect(managed_roles[0], db):
                self.revoked.add(db)
        try:
            rows = self._psql(
                "SELECT usename FROM pg_catalog.pg_stat_activity WHERE usename = ANY(%s)"
                % _sql_literal(managed_roles or ["mega_app"])
            )
            self.writers = [row[0] for row in rows if row]
        except UpdateError:
            self.writers = []
        return self

    def can_connect(self, role, db):
        rows = self._psql(
            "SELECT has_database_privilege(%s, %s, 'CONNECT')" % (_sql_literal(role), _sql_literal(db))
        )
        return bool(rows and rows[0] and rows[0][0])

    def query_in(self, database, sql, params=None):
        self.queries.append((sql, list(params or [])))
        if sql.strip() == "SELECT current_user, current_database()":
            sql = "SELECT current_user AS role, current_database() AS db"
        pre = _pgmod()
        sm = _secrets()
        if sql in (sm.DB_SQL, sm.ACL_SQL, sm.DEFAULT_ACL_SQL, sm.MEMBER_SQL,
                   pre.MAINTENANCE_ACL_SQL, pre.PREIMAGE_ROLE_SQL):
            # Preserve SQL NULLs, signed limits, ACL arrays and nested settings.
            wrapped = "SELECT row_to_json(sample) AS evidence FROM (" + sql + ") AS sample"
            data = self._psql(wrapped, params, database=database, headers=True)
            return [json.loads(row["evidence"]) for row in data]
        rows = self._psql(sql, params, database=database, headers=True)
        if "has_schema_privilege" in sql:
            for row in rows:
                if isinstance(row, dict) and "create_priv" not in row and len(row) == 1:
                    row["create_priv"] = next(iter(row.values()))
        return rows

    def execute_in(self, database, sql, params=None):
        self.query_in(database, sql, params)
        return []

    def query(self, sql, params=None):
        self.queries.append((sql, list(params or [])))
        rows = self._psql(sql, params, database=self._database_for(sql, params))
        if "datacl" in sql and rows and rows[0] and len(rows[0]) > 1 and rows[0][1] in ("", None):
            name = params[0] if params else rows[0][0]
            fallback = self._psql(
                "SELECT COALESCE(datacl::text, acldefault('d', datdba)::text) FROM pg_catalog.pg_database WHERE datname = %s"
                % _sql_literal(name)
            )
            if fallback and fallback[0]:
                rows[0][1] = fallback[0][0]
        change = _CONNECT_SQL_RE.fullmatch(sql)
        if change:
            log = self.revokes if change.group(1) == "REVOKE" else self.grants
            log.append(_unquote_ident(change.group(3)))
            self.refresh_state()
        return rows

    def execute(self, sql, params=None):
        self.query(sql, params)
        return []

    def open_production_entry(self):
        roles = list(self.spec.get("managed_roles") or [])
        for db in self.spec.get("managed_dbs") or []:
            role = (self.spec.get("business_roles") or {}).get(db) or (roles[0] if roles else None)
            if role and not self.can_connect(role, db):
                raise UpdateError("UPDATE_PRECHECK_FAILED", "production entry is still closed for %s" % db)
        if not self.production_open:
            self.production_opens += 1
            self.production_open = True
        self.host_15433 = True
        self.rustfs_writable = True

    def _client_image(self):
        # psql itself works across server versions. Dumps use tool_image().
        return os.environ.get("MEGA2_UPDATE_PG_CLIENT_IMAGE") or self.spec.get("pg_image") or "postgres:16"

    def _ensure_psql_client(self):
        if self._inside or shutil.which("psql") or self._client_name:
            return
        name = os.environ.get("MEGA2_UPDATE_PSQL_CLIENT") or ("mega2-upd-psql-" + os.urandom(4).hex())
        image = self._client_image()
        net_args = ["--network", "host"] if self._use_host_network(self.dsn, image=image) else []
        proc = subprocess.run(
            ["docker", "run", "-d", "--name", name, *net_args, "--entrypoint", "sleep",
             "--label", "mega2.project=%s" % self.spec.get("project"), "--label", "%s=psql" % VERIFY_CLONE_LABEL,
             image, "86400"],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise UpdateError("UPDATE_PRECHECK_FAILED", (proc.stderr or proc.stdout or "psql client failed").strip())
        self._client_name = name

    def close(self):
        self._close_session()
        if self._tools_name:
            _docker(["rm", "-fv", self._tools_name])
            self._tools_name = None
        self._host_net = None
        if not self._client_name:
            return
        subprocess.run(["docker", "rm", "-fv", self._client_name], capture_output=True, text=True)
        self._client_name = None


def _repo_name(repo):
    """One spelling for a repository. Docker Hub names have three."""
    text = str(repo or "")
    for prefix in ("index.docker.io/", "docker.io/", "library/"):
        text = text.removeprefix(prefix)
    return text


def _image_repo_digest(docker, image_ref, repo=None):
    """``(image id, digest, all RepoDigests)``. The digest is one of ``repo``, if named.

    One image can be known under several repositories and digests, so the
    position in the list means nothing.
    """
    rc, out, err = docker.run(["image", "inspect", image_ref])
    if rc != 0:
        return None, None, []
    try:
        payload = json.loads(out)
    except (TypeError, ValueError):
        return None, None, []
    if isinstance(payload, list):
        payload = payload[0] if payload else {}
    image_id = payload.get("Id")
    digests = [str(item) for item in (payload.get("RepoDigests") or []) if "@sha256:" in str(item)]
    own = [item for item in digests if repo is None or _repo_name(item.split("@", 1)[0]) == _repo_name(repo)]
    digest = own[0].split("@sha256:", 1)[1] if own else None
    return image_id, digest, digests


def _repo_of(image_ref):
    text = str(image_ref or "")
    if "@sha256:" in text:
        return text.split("@sha256:", 1)[0]
    if ":" in text and not text.startswith("sha256:"):
        return text.rsplit(":", 1)[0]
    return text


def _cli_spec(root, project, docker):
    mf = _manifest()
    document = mf.load_manifest(mf.manifest_path(root))
    if document is None:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "deployment manifest is missing")
    spec = base_spec(project=project, generation=int(document.get("generation") or 0))
    fence = load_fence(root) or {}
    if fence.get("tx_id"):
        spec["tx_id"] = fence["tx_id"]
    else:
        spec["tx_id"] = "tx" + os.urandom(4).hex()
    if os.environ.get("MEGA2_UPDATE_MODE"):
        spec["mode"] = os.environ["MEGA2_UPDATE_MODE"]
    elif docker is not None:
        web = {"megaui-next", "website-db-init"} & set(docker.containers)
        spec["mode"] = "megaui" if web else "storage-only"
    if os.environ.get("MEGA2_UPDATE_MANAGED_DBS"):
        spec["managed_dbs"] = [item for item in os.environ["MEGA2_UPDATE_MANAGED_DBS"].split(",") if item]
        spec["apply_order"] = list(spec["managed_dbs"])
    if os.environ.get("MEGA2_UPDATE_MANAGED_ROLES"):
        spec["managed_roles"] = [item for item in os.environ["MEGA2_UPDATE_MANAGED_ROLES"].split(",") if item]
    if os.environ.get("MEGA2_UPDATE_CONTROL_ROLE"):
        spec["control_role"] = os.environ["MEGA2_UPDATE_CONTROL_ROLE"]
    # base_spec holds fixture values. A live update measures each of these.
    for key in ("pg_image", "pgdata", "helper_image", "bridge_recorded", "bridge_live", "target_server_address",
                "pg_identity_recorded", "pg_identity_live", "business_dsn", "migrator_dsn", "unrelated_db",
                "candidate_digest", "candidate_image_id"):
        spec[key] = None
    spec["unrelated_db"] = os.environ.get("MEGA2_UPDATE_UNRELATED_DB") or None
    if fence.get("old_image_id"):
        spec["old_image_id"] = fence["old_image_id"]
    if fence.get("candidate_image_id"):
        spec["candidate_image_id"] = fence["candidate_image_id"]
    if fence.get("candidate_digest"):
        spec["candidate_digest"] = fence["candidate_digest"]
    pins = document.get("pinned_images") or {}
    services = []
    live = getattr(docker, "containers", {}) if docker is not None else {}
    names = sorted(live) if live else sorted(pins)
    for name in names:
        container = live.get(name) or {}
        labels = ((container.get("Config") or {}).get("Labels") or {})
        if isinstance(labels, dict) and labels.get("mega2.stage-b"):
            continue
        entry = pins.get(name) if isinstance(pins.get(name), dict) else {}
        image_id = container.get("image_id") or entry.get("image_id") or spec["old_image_id"]
        svc = make_container(
            name,
            running=bool(container.get("running", True)),
            restart_policy=container.get("restart_policy") or "unless-stopped",
            image_id=image_id,
        )
        image_ref = entry.get("image_ref") or container.get("image") or container.get("Config", {}).get("Image") or name
        svc["tag"] = image_ref
        svc["image"] = image_ref
        svc["repo"] = os.environ.get("MEGA2_UPDATE_REPO") or _repo_of(image_ref) or spec.get("repo")
        if docker is not None:
            _image_id, repo_digest, digests = _image_repo_digest(docker, image_id, svc["repo"])
            if digests:
                svc["repo_digests"] = digests
            # An image without a digest of this repository has nothing to pull again.
            svc["repo_digest"] = "sha256:" + repo_digest if repo_digest else None
        if entry.get("image_id") and fence.get("writes_open_commit"):
            svc["candidate_image_id"] = entry.get("image_id")
        services.append(svc)
    if not services:
        if docker is None:
            return spec, document
        raise UpdateError("UPDATE_PRECHECK_FAILED", "no live update service was found")
    spec["services"] = services
    primary = next((svc for svc in services if svc["name"] == "mega2"), services[0])
    spec["old_image_id"] = primary["old_image_id"]
    spec["repo"] = primary.get("repo") or spec["repo"]
    spec["tables"] = {}
    spec["sequences"] = {}
    if docker is not None:
        docker.help_images = {
            "old": primary.get("image_id") or spec["old_image_id"],
            "candidate": spec.get("candidate_image_id") or primary.get("image_id"),
        }
    return spec, document


def _deployment_values(root):
    """Effective options: saved state, then the environment."""
    from deploy_local.py import config_loader
    saved = Path(root).parent.parent / "deploy-state.json"
    try:
        state = config_loader.load_state(saved_path=saved if saved.is_file() else None, environ=os.environ,
                                         require_external_secrets=False)
    except Exception as exc:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "deployment configuration is not usable: %s" % exc) from exc
    return state["values"]


def _container_env(docker, service):
    data = (docker.containers or {}).get(service) or {}
    return dict(item.partition("=")[::2] for item in (data.get("Config") or {}).get("Env") or [])


def _configured_dsn(root, docker, values, variable, option, filename=None, key=None, service=None):
    """First configured DSN: environment, option, private env file, deployed container."""
    found = os.environ.get(variable) or values.get(option)
    path = Path(root) / filename if filename else None
    if not found and path is not None and path.is_file():
        found = _secrets().read_env(path).get(key)
    if not found and service:
        found = _container_env(docker, service).get(key)
    return found or None


def _dsn_on(dsn, database):
    """The same login and server with another database."""
    parts = urlsplit(dsn)
    return urlunsplit((parts.scheme, parts.netloc, "/" + quote(database, safe=""), parts.query, parts.fragment))


def _controller_dsn(values):
    dsn = (os.environ.get("MEGA2_UPDATE_PG_DSN") or os.environ.get("MEGA2_PG_DSN")
           or values.get("database.external_admin_url"))
    if not dsn:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "update requires MEGA2_UPDATE_PG_DSN")
    return dsn


def apply_connections(spec, root, docker, values):
    """Give each role its own DSN. No role borrows the controller session."""
    controller = _controller_dsn(values)
    target = parse_pg_dsn(controller)

    def reachable(dsn):
        # A service name resolves only inside the Compose network. The
        # controller DSN is the published address of that same server.
        if dsn and parse_pg_dsn(dsn)["host"] in docker.containers:
            host = target["host"]
            return rewrite_dsn_host(dsn, "%s:%s" % ("[%s]" % host if ":" in host else host, target["port"]))
        return dsn

    def configured(*args):
        return reachable(_configured_dsn(root, docker, values, *args))

    business = configured("MEGA2_UPDATE_BUSINESS_DSN", "database.external_mega2_url",
                          "mega2.env", "MEGA_DATABASE__DB_URL", "mega2")
    if not business:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "the mega2 business DSN is not configured")
    megaui = views = None
    if spec["mode"] == "megaui":
        megaui = configured("MEGA2_UPDATE_MEGAUI_DSN", "database.external_megaui_url",
                            "megaui-next.env", "DATABASE_URL", "megaui-next")
        if not megaui:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "the megaui business DSN is not configured")
        views = configured("MEGA2_UPDATE_VIEWS_DSN", "database.external_views_url")
    migrator = configured("MEGA2_UPDATE_MIGRATOR_DSN", "database.external_migrator_url",
                          "website-db-init.env", "DATABASE_URL", "website-db-init")
    engine = configured("MEGA2_UPDATE_MEGA2_MIGRATOR_DSN", "database.external_mega2_migrator_url")
    export = configured("MEGA2_UPDATE_EXPORT_DSN", "database.external_export_url")
    db_init = configured("MEGA2_UPDATE_DB_INIT_ADMIN_DSN", "database.external_db_init_admin_url")
    served = [dsn for dsn in (business, megaui, views) if dsn]
    if migrator and dsn_user(migrator) in {dsn_user(dsn) for dsn in served}:
        # The write lock removes CONNECT from business roles, so such a role
        # cannot also run the migration.
        migrator = None
    mega2_database = parse_pg_dsn(business)["database"]
    megaui_database = parse_pg_dsn(megaui)["database"] if megaui else None
    if engine:
        _require_database(engine, mega2_database, "engine migrator URL")
    if migrator and megaui_database:
        _require_database(migrator, megaui_database, "website migrator URL")
    spec.update(
        business_dsn=business, megaui_dsn=megaui, views_dsn=views,
        # The controller may stand in for the website migrator, but on the website database.
        migrator_dsn=migrator or (_dsn_on(controller, megaui_database) if megaui_database else controller),
        helper_admin_dsn=db_init or _dsn_on(controller, "postgres"),
        external_mega2_migrator_url=engine, external_db_init_admin_url=db_init, external_export_url=export,
        external_admin_urls=_admin_urls(controller),
        external_export_urls={"storage-only": export, "megaui": export} if export else {},
        export_role=dsn_user(export) if export else None,
        mega2_database=mega2_database, megaui_database=megaui_database,
        business_roles={parse_pg_dsn(dsn)["database"]: dsn_user(dsn) for dsn in reversed(served)},
    )
    roles = {}
    for dsn in (engine, migrator, export, db_init, *served):
        if dsn:
            roles[dsn_user(dsn)] = dsn
    spec["role_dsns"] = roles
    if not os.environ.get("MEGA2_UPDATE_MANAGED_DBS"):
        spec["managed_dbs"] = list(dict.fromkeys(parse_pg_dsn(dsn)["database"] for dsn in served))
        spec["apply_order"] = list(spec["managed_dbs"])
    if not os.environ.get("MEGA2_UPDATE_MANAGED_ROLES"):
        spec["managed_roles"] = list(dict.fromkeys(dsn_user(dsn) for dsn in served))
    if not os.environ.get("MEGA2_UPDATE_CONTROL_ROLE"):
        spec["control_role"] = dsn_user(controller)
    return controller


def apply_topology(spec, docker, values):
    """Find the PostgreSQL service, its image and its installed PGDATA."""
    service = docker.containers.get("postgres")
    external = values.get("database.mode") == "external" or values.get("database.external_mega2_url") or not service
    spec["pg_topology"] = "external" if external else "builtin"
    if external:
        return
    spec["sql_service"] = "postgres"
    spec["pg_image"] = service["image_id"]
    directory = _container_env(docker, "postgres").get("PGDATA") or "/var/lib/postgresql/data"
    spec["pgdata_dir"] = directory
    for mount in service.get("Mounts") or []:
        target = str(mount.get("Destination") or "").rstrip("/")
        if directory == target or directory.startswith(target + "/"):
            spec["pgdata"] = mount.get("Name") if mount.get("Type") == "volume" else mount.get("Source")
            spec["pgdata_target"] = target
    if not spec.get("pgdata"):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "installed PGDATA is not mounted")


def _website_service(docker, project):
    """The deployed initializer. A bypassed one is read from its Compose files."""
    data = docker.containers.get("website-db-init")
    if not data:
        return None
    config = data.get("Config") or {}
    if list(config.get("Cmd") or []) != website_command():
        return data
    labels = config.get("Labels") or {}
    files = [item for item in str(labels.get("com.docker.compose.project.config_files") or "").split(",")
             if item and Path(item).name != "pinned-images-override.yml"]
    if not files:
        raise UpdateError("INIT_EVIDENCE_AMBIGUOUS", "website-db-init is bypassed and has no Compose source")
    argv = ["compose", "-p", project]
    if labels.get("com.docker.compose.project.working_dir"):
        argv += ["--project-directory", labels["com.docker.compose.project.working_dir"]]
    for item in files:
        argv += ["-f", item]
    rendered = _docker_ok(argv + ["config", "--format", "json"], "Compose configuration is not readable")
    service = (json.loads(rendered).get("services") or {}).get("website-db-init") or {}
    command = service.get("command")
    if not isinstance(command, list) or not command or command == website_command():
        raise UpdateError("INIT_EVIDENCE_AMBIGUOUS", "website-db-init has no migration command")
    env = ["%s=%s" % item for item in (service.get("environment") or {}).items()]
    return dict(data, Config=dict(config, Cmd=command, Env=env))


def _supports_migrate(docker, image):
    rc, out, err = docker.run(["run", "--rm", "--network", "none", "--entrypoint", "mega2", image,
                               "service", "migrate", "--help"])
    return rc == 0 and "migrate" in (out or "") + (err or "")


def apply_stage_b_images(spec, docker):
    """Helper images come from the candidate services of this deployment."""
    by_name = {svc["name"]: svc for svc in spec["services"]}
    mega = by_name.get("mega2") or {}
    spec["mega2_image"] = mega.get("candidate_image_id")
    spec["migrator_supported"] = bool(spec["mega2_image"]) and _supports_migrate(docker, spec["mega2_image"])
    website = _website_service(docker, spec["project"])
    if website:
        spec["website_service"] = website
        spec["website_init_command"] = list((website.get("Config") or {}).get("Cmd") or [])
        spec["helper_image"] = by_name["website-db-init"].get("candidate_image_id")


OTHER_DATABASE_SQL = (
    "SELECT d.datname FROM pg_catalog.pg_database d WHERE d.datallowconn AND NOT d.datistemplate "
    "AND d.datname <> 'postgres' AND NOT d.datname = ANY(%s) "
    "AND has_database_privilege(d.oid, 'CONNECT') AND has_database_privilege(d.oid, 'TEMP') ORDER BY 1 LIMIT 1"
)
OWNER_SQL = (
    "SELECT pg_get_userbyid(c.relowner) FROM pg_catalog.pg_class c "
    "WHERE c.oid = to_regclass(%s)"
)


def apply_server_facts(spec, pg):
    """Facts that only the live server can answer."""
    if not spec.get("unrelated_db"):
        spec["unrelated_db"] = rows_value(pg.query(OTHER_DATABASE_SQL, [list(spec["managed_dbs"])]))
    table = pg._table(spec["mega2_database"], "seaql_migrations")
    if table:
        spec["mega2_schema_owner"] = rows_value(pg._psql(OWNER_SQL, [table], database=spec["mega2_database"]))
    address = rows_value(pg.query("SELECT inet_server_addr() AS server_address"))
    # A recovery takes the recorded address from its fence and compares it with this one.
    spec["bridge_recorded"] = spec["bridge_live"] = spec["target_server_address"] = str(address or "local")


def _installed_identity(spec):
    """System identifier read from the PGDATA files, not from the server."""
    out = _docker_ok(["run", "--rm", "--network", "none", "--entrypoint", "pg_controldata",
                      "-v", "%s:%s:ro" % (spec["pgdata"], spec["pgdata_target"]), spec["pg_image"], spec["pgdata_dir"]],
                     "installed PGDATA is not readable", secrets_env={"LC_ALL": "C"})
    match = re.search(r"^Database system identifier:\s+(\d+)$", out, re.M)
    return match.group(1) if match else None


def recorded_identity(spec, root, document, fence, pg):
    """The PostgreSQL identity from a source other than the controller session."""
    recorded = (fence.get("pg_identity_recorded") or document.get("pg_identity_recorded")
                or os.environ.get("MEGA2_UPDATE_PG_SYSTEM_IDENTIFIER"))
    path = Path(root) / "pg-physical-identity.json"
    if not recorded and path.is_file():
        recorded = json.loads(path.read_text(encoding="utf-8")).get("system_identifier")
    if not recorded and spec.get("pg_topology") == "builtin":
        recorded = _installed_identity(spec)
    if not recorded and parse_pg_dsn(spec["business_dsn"])["host"]:
        # First update: the server that the deployed service itself uses.
        recorded = _identity_as(pg, spec, dsn_user(spec["business_dsn"]))
    if not recorded:
        raise UpdateError("PG_IDENTITY_METADATA_MISMATCH", "recorded PostgreSQL identity is missing")
    return str(recorded)


def _identity_as(pg, spec, role):
    pg.use(parse_pg_dsn(pg.dsn_for_role(role))["database"], role)
    try:
        return read_system_identifier(pg)
    finally:
        pg.use_controller(spec["mega2_database"])


def prove_one_cluster(pg, spec, recorded):
    """Each configured DSN must reach the recorded cluster."""
    for role in [dsn_user(pg.dsn), *spec["role_dsns"]]:
        if _identity_as(pg, spec, role) != recorded:
            raise UpdateError("PG_IDENTITY_METADATA_MISMATCH", "system_identifier mismatch for role %s" % role)


def _manifest_usable(path):
    mf = _manifest()
    try:
        document = mf.load_manifest(path)
        mf.validate_manifest(document)
    except Exception as exc:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "deployment manifest is not usable: %s" % exc) from exc
    return document


REENTRY_PHASES = frozenset({"prepared", "updating_intent", "fencing_services_and_db", "stage_b_mutating",
                            RESTORE_COMPLETE, "cleared", "writes-open"})


def _recoverable_fence(root, project, document):
    """An unfinished fence of this project and generation can be re-entered."""
    path = fence_path(root)
    if not path.is_file() or path.is_symlink():
        return False
    try:
        fence = load_fence(root)
    except ValueError:
        return False
    if not isinstance(fence, dict) or fence.get("subphase") not in REENTRY_PHASES:
        return False
    if not _manifest()._proven_update_fence(path, project=project, expected_tx=fence.get("tx_id")):
        return False
    return fence.get("generation") == document.get("generation")


def _rollback_pending(root, project, document):
    """The last rollback step replaced the manifest but its directory sync failed."""
    return _recoverable_fence(root, project, document) and load_fence(root).get("subphase") == "cleared"


def _cli_preflight(dry_run):
    root, project = _authority_root()
    before = file_snapshot(root) if root.exists() else {}
    mf = _manifest()
    path = mf.manifest_path(root)
    if dry_run and not path.is_file():
        if root.exists() and file_snapshot(root) != before:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "dry-run wrote disk")
        return root, project, None, None
    if not path.is_file():
        raise UpdateError("UPDATE_PRECHECK_FAILED", "deployment manifest is missing")
    document = _manifest_usable(path)
    if document.get("project") not in (None, project):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "manifest project does not match")
    for name in ("backup-fence-state.json", "restore-fence-state.json"):
        if (root / name).is_file():
            raise UpdateError("RESIDUAL_FENCE_STATE", name)
    fence_file = root / FENCE_NAME
    expected_tx = document.get("writes_open_tx")
    proven_fence = fence_file.is_file() and mf._proven_update_fence(
        fence_file, project=project, expected_tx=expected_tx
    ) and _commit_evidence({"project": project, "tx_id": expected_tx}, document, load_fence(root))
    resumable = proven_fence or _recoverable_fence(root, project, document)
    if fence_file.is_file() and (dry_run or not resumable):
        raise UpdateError("RESIDUAL_FENCE_STATE", FENCE_NAME)
    _require_no_residue(root, project)
    spec, _document = _cli_spec(root, project, None)
    pending = mf.pending_sync(path)
    # Offline preflight can validate disk evidence only. The write path
    # checks live authority and runtime prerequisites under the project lock.
    if pending and (dry_run or not (proven_fence or _rollback_pending(root, project, document))):
        raise UpdateError("MANIFEST_DIR_SYNC_REQUIRED", "pending update sync lacks a proven commit")
    if Path(document["authority_root"]).resolve() != root.resolve():
        raise UpdateError("AUTHORITY_CONFLICT", "manifest authority root does not match")
    if document.get("challenge_state") in mf.WRITE_DISABLED_CHALLENGE_STATES:
        raise UpdateError("WRITE_AUTHORITY_FENCED", "deployment is fenced")
    if dry_run and root.exists() and file_snapshot(root) != before:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "dry-run wrote disk")
    return root, project, spec, document


def cli_dry_run(args):
    try:
        _cli_preflight(True)
    except UpdateError as exc:
        return refuse(exc.code, exc.message)
    print("UPDATE_DRY_RUN_PREFLIGHT")
    return 0


def _candidate_map():
    raw = os.environ.get("MEGA2_UPDATE_CANDIDATES")
    if not raw:
        return {}
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "MEGA2_UPDATE_CANDIDATES is not JSON") from exc
    if not isinstance(payload, dict):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "MEGA2_UPDATE_CANDIDATES must be an object")
    return {str(key): str(value) for key, value in payload.items()}


def _digest_text(value):
    text = str(value or "")
    if text.startswith("sha256:"):
        text = text.split(":", 1)[1]
    if "@sha256:" in text:
        text = text.split("@sha256:", 1)[1]
    return text


def _ensure_candidate_image(spec, docker):
    mapping = _candidate_map()
    single = os.environ.get("MEGA2_UPDATE_CANDIDATE_DIGEST") or spec.get("candidate_digest")
    existed = [svc for svc in spec.get("services") or [] if svc.get("existed", True)]
    if not existed:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "no live update service was found")
    if not mapping and not single:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "update requires MEGA2_UPDATE_CANDIDATE_DIGEST")
    single_repo = None
    if single and not mapping:
        digest = _digest_text(single)
        matched = []
        for svc in existed:
            repo = svc.get("repo")
            ref = "%s@sha256:%s" % (repo, digest)
            if docker.has_image(ref) or len(existed) == 1:
                matched.append(svc["name"])
                single_repo = repo
        if len(existed) > 1 and len(matched) != 1:
            # A single digest applies only to the repository that contains it.
            matched = []
            for svc in existed:
                repo = svc.get("repo")
                ref = "%s@sha256:%s" % (repo, digest)
                if docker.has_image(ref):
                    matched.append(svc["name"])
            if not matched:
                raise UpdateError("UPDATE_PRECHECK_FAILED", "candidate digest does not match a live service repository")
        targets = set(matched or [svc["name"] for svc in existed])
    else:
        targets = set(mapping) if mapping else {svc["name"] for svc in existed}
    upgraded = None
    for svc in existed:
        repo = svc.get("repo")
        if not repo:
            raise UpdateError("UPDATE_PRECHECK_FAILED", "candidate repository is missing for %s" % svc["name"])
        if svc["name"] in targets:
            digest = _digest_text(mapping.get(svc["name"]) or single)
        else:
            digest = _digest_text(svc.get("repo_digest") or "")
            if not digest:
                svc["candidate_image_id"] = svc.get("old_image_id") or svc.get("image_id")
                svc["candidate_digest"] = None
                svc["candidate_keep_current"] = True
                continue
        ref = "%s@sha256:%s" % (repo, digest)
        if not docker.has_image(ref):
            rc, out, err = docker.run(["pull", ref])
            if rc != 0:
                raise UpdateError("CANDIDATE_PULL_FAILED", err or out or "candidate pull failed")
        image_id, _found, digests = _image_repo_digest(docker, ref)
        if not image_id:
            raise UpdateError("CANDIDATE_PULL_FAILED", "candidate image id is missing after pull")
        if digests and not any(item.endswith("@sha256:" + digest) for item in digests):
            raise UpdateError("CANDIDATE_PULL_FAILED", "the local image does not have the requested digest")
        svc["pre_update"] = {key: svc.get(key) for key in ("tag", "image", "repo_digest", "repo_digests")}
        # The requested digest stays the reference. The pull before the fence uses it again.
        svc["candidate_digest"] = digest
        svc["candidate_image_id"] = image_id
        svc["registry_digest"] = "sha256:" + digest
        svc["repo_digest"] = svc["registry_digest"]
        if digests:
            svc["repo_digests"] = digests
        if svc["name"] in targets and (upgraded is None or svc["name"] == "mega2"):
            upgraded = svc
    if upgraded is None:
        upgraded = existed[0]
    spec["candidate_digest"] = upgraded.get("candidate_digest")
    spec["candidate_image_id"] = upgraded.get("candidate_image_id")
    docker.help_images = {
        "old": existed[0].get("image_id") or spec.get("old_image_id"),
        "candidate": spec.get("candidate_image_id") or existed[0].get("image_id"),
    }
    return spec["candidate_image_id"]


def _live_compose_version(docker):
    rc, out, err = docker.run(["compose", "version", "--short"])
    version = str(out or "").strip().splitlines()
    if rc != 0 or not version:
        raise UpdateError("COMPOSE_OVERRIDE_UNSUPPORTED", err or "Docker Compose version evidence is unavailable")
    return version[0]


def _admin_urls(dsn):
    public, _password = _public_dsn(dsn)
    parts = urlsplit(public)
    admin = urlunsplit((parts.scheme, parts.netloc, "/postgres", parts.query, parts.fragment))
    return {"storage-only": admin, "megaui": admin}




def _live_precheck(spec, docker, pg):
    pre = _pgmod()
    spec["compose_version"] = _live_compose_version(docker)
    _wrap_pg(pre.require_old_images, docker, spec["services"], spec["project"])
    _wrap_pg(pre.require_compose, spec["compose_version"])
    _wrap_pg(pre.require_admin_urls, spec["external_admin_urls"])
    if pg.revokes:
        raise UpdateError("UPDATE_PRECHECK_FAILED", "ACCESS SHARE ran after a revoke")
    reader = spec.get("export_role") or spec["control_role"]
    _wrap_pg(pre.read_all_tables, pg, spec.get("tables") or {}, spec["managed_dbs"], role=reader)
    _wrap_pg(pre.require_sequences, pg, spec.get("sequences") or {}, spec["managed_dbs"], role=reader)
    _wrap_pg(pre.require_create, pg, spec["managed_dbs"], spec.get("business_dsn"), spec=spec)
    _wrap_pg(pre.require_rls, pg, spec["managed_dbs"], role=reader)
    _wrap_pg(pre.require_no_prepared, pg, spec["managed_dbs"])


def _lock_owner(root):
    mf = _manifest()
    identity = mf.host_identity()
    exists, starttime = mf.process_state(os.getpid())
    if not exists or starttime in (None, ""):
        raise UpdateError("UPDATE_PRECHECK_FAILED", "cannot prove the update process identity")
    return {
        "host_id": identity.get("host_id"),
        "boot_id": identity.get("boot_id"),
        "pid": os.getpid(),
        "pid_starttime": starttime,
        "authority_root": str(root),
    }


def _require_no_residue(root, project):
    """Files of an unknown transaction block the update. They are never cleaned up here."""
    leftover = residual_names(root, project=project, expected_tx=(load_fence(root) or {}).get("tx_id"))
    if leftover:
        raise UpdateError("RESIDUAL_FENCE_STATE", leftover[0])


def _require_authority(root, project, client):
    mf = _manifest()
    info = mf.inspect_local_write_authority(
        mf.manifest_path(root), "update", read_only=True, docker=client,
        expected_tx=(load_fence(root) or {}).get("tx_id"), authority_root=root, project=project,
    )
    if not info.get("allowed"):
        err = info.get("error") or {}
        raise UpdateError(err.get("code") or "WRITE_AUTHORITY_FENCED", err.get("message") or "authority refused")


def _reconcile_pending_sync(root, project):
    mf = _manifest()
    path = mf.manifest_path(root)
    if not mf.pending_sync(path):
        return
    document = mf.load_manifest(path) or {}
    fence = load_fence(root) or {}
    spec = {"project": project, "tx_id": fence.get("tx_id")}
    if (fence.get("tx_id") and _commit_evidence(spec, document, fence)) or _rollback_pending(root, project, document):
        mf.complete_pending_sync(path)
        return
    raise UpdateError(
        "MANIFEST_DIR_SYNC_REQUIRED",
        "parent directory sync failed after os.replace; only a proven writes-open commit can reconcile",
    )


def _writes_open_resume(spec, root, document, fence):
    """Only a commit that reached the manifest rolls forward."""
    return bool(fence) and _commit_evidence(spec, document, fence)


def _spec_from_fence(spec, fence):
    """Recover the recorded scope. The live containers are already stopped."""
    restored = dict(spec)
    for key in ("tx_id", "managed_dbs", "managed_roles", "apply_order", "control_role", "unrelated_db", "old_image_id"):
        if fence.get(key):
            restored[key] = fence[key]
    for key in RECOVERY_FACTS:
        if key in fence:
            restored[key] = fence[key]
    if fence.get("sql_networks") and fence.get("bridge_recorded"):
        # The bundled server has no bridge address while it is isolated, and it
        # still opens its own PGDATA. An external server is compared live.
        restored["bridge_live"] = fence["bridge_recorded"]
    services = []
    recorded = {snap["name"]: snap for snap in fence.get("pre_stop_services") or [] if isinstance(snap, dict)}
    for svc in spec["services"]:
        snap = recorded.get(svc["name"])
        if snap is None:
            services.append(dict(svc, existed=False))
            continue
        running = bool(snap.get("was_running", snap.get("running")))
        services.append(dict(svc, restart_policy=snap.get("restart_policy"), running=running, was_running=running,
                             image_id=snap.get("image_id"), old_image_id=snap.get("image_id")))
    missing = set(recorded) - {svc["name"] for svc in services}
    if missing:
        raise UpdateError("RESIDUAL_FENCE_STATE", "service %s of the unfinished update is missing" % sorted(missing)[0])
    restored["services"] = services
    return restored


def recover_interrupted_update(spec, root, docker, pg, fence):
    """Return production to its state before an uncommitted update.

    Each branch is repeatable. The fence stays until its branch completes, so
    a second failure can be re-entered from the same phase.
    """
    spec = _spec_from_fence(spec, fence)
    phase = fence.get("subphase")
    if phase in ("prepared", "updating_intent"):
        reenter_update(spec, root, docker, pg)
        return phase
    if phase == "fencing_services_and_db" and not fence.get("commit_prepared"):
        rollback_refusal(spec, root, docker, pg)
        return phase
    if phase == "writes-open" or phase == "fencing_services_and_db":
        # The commit may have moved the current tags and the pins, so the
        # full reset has to follow.
        if fence.get("stage_b_backup"):
            fence["subphase"] = "stage_b_mutating"
        else:
            restore_acl_preimage(pg, spec, fence.get("orig_managed_db_acl") or {})
            fence["subphase"] = "cleared"
        write_fence(root, fence)
    if fence["subphase"] in ("stage_b_mutating", RESTORE_COMPLETE):
        rollback_stage_b(spec, root, docker, pg)
    elif fence["subphase"] != "cleared":
        raise UpdateError("RESIDUAL_FENCE_STATE", "update phase %s has no recovery" % phase)
    finalize_rollback(spec, root, docker, pg)
    return phase


def _rollback_failed_update(spec, root, docker, pg):
    """Undo a failed update. Return the reason when the undo is incomplete."""
    mf = _manifest()
    path = mf.manifest_path(root)
    try:
        document = mf.load_manifest(path) or {}
        fence = load_fence(root)
        if not fence or _commit_evidence(spec, document, fence):
            return None
        pg.use_controller(spec["mega2_database"])
        recover_interrupted_update(spec, root, docker, pg, fence)
    except Exception as exc:
        return "%s: %s" % (getattr(exc, "code", None) or type(exc).__name__, exc)
    return None


def _failure_text(message, undo):
    if not undo:
        return message
    return "%s; rollback is incomplete (%s); the fence is kept, run update again to resume" % (message, undo)


def _sweep_unfenced(root, project, docker):
    """Remove candidate tags and dumps of a run that stopped before its fence."""
    if list(Path(root).glob("*-fence-state.json")):
        return
    for tag in list(docker.tags):
        if re.fullmatch(r"mega2-candidate/%s/[^:/]+:tx[0-9a-f]{8}" % re.escape(project), tag):
            rc, out, err = docker.run(["rmi", tag])
            if rc != 0:
                raise UpdateError("RESIDUAL_FENCE_STATE", err or out or "stale candidate tag was not removed")
    for path in Path(root).iterdir():
        if re.fullmatch(r"stage-b-(?:pg|helper|backup|check)-tx[0-9a-f]{8}(?:-\d+)?\.(?:env|sql)", path.name):
            path.unlink()


def _recovered_spec(spec, root, project, docker):
    """A new transaction for the update that follows a recovery."""
    fresh, document = _cli_spec(root, project, docker)
    kept = dict(spec)
    for key in ("tx_id", "generation", "services", "old_image_id", "repo", "candidate_digest", "candidate_image_id"):
        kept[key] = fresh.get(key)
    return kept, document


def cli_update(args):
    stage_started = False
    pg = None
    docker = None
    lock = None
    lock_client = None
    spec = None
    root = None
    try:
        root, project, spec, document = _cli_preflight(False)
        values = _deployment_values(root)
        _controller_dsn(values)
        mf = _manifest()
        lock_client = mf.DockerClient()
        if not mf.pending_sync(mf.manifest_path(root)):
            # A refusal must come before any cleanup. The preflight has already
            # proven a pending commit, which has to be made durable first.
            _require_authority(root, project, lock_client)
        anchor = mf.resolve_anchor_image(project, lock_client)
        lock = mf.acquire_lock(project, root, lock_client, anchor, _lock_owner(root))
        _reconcile_pending_sync(root, project)
        _require_no_residue(root, project)
        _require_authority(root, project, lock_client)
        fence = load_fence(root) or {}
        sweep_verify_clones(project)
        docker = _CliDocker(project)
        _sweep_unfenced(root, project, docker)
        spec, document = _cli_spec(root, project, docker)
        apply_topology(spec, docker, values)
        dsn = apply_connections(spec, root, docker, values)
        isolated = None
        if spec.get("sql_service") and (fence.get("sql_networks") or fence.get("subphase") == "stage_b_mutating"):
            _start_sql_service(spec, docker, None, fence.get("stage_b_helpers") or [])
            if fence.get("sql_networks"):
                # The interrupted run closed the host port. It stays closed until the recovery opens it.
                isolated = docker.containers[spec["sql_service"]]["Id"]
        pg = _CliPg(dsn, spec, isolated)
        pg.use_controller(spec["mega2_database"])
        apply_server_facts(spec, pg)
        recorded = recorded_identity(spec, root, document, fence, pg)
        if fence:
            # Business roles may have no CONNECT here, so only the controller answers.
            if read_system_identifier(pg) != recorded:
                raise UpdateError("PG_IDENTITY_METADATA_MISMATCH", "system_identifier mismatch")
        else:
            prove_one_cluster(pg, spec, recorded)
        spec["pg_identity_recorded"] = spec["pg_identity_live"] = recorded
        if _writes_open_resume(spec, root, document, fence):
            result = resume_writes_open(spec, root, docker, pg)
        else:
            if fence:
                phase = recover_interrupted_update(spec, root, docker, pg, fence)
                print("UPDATE_RECOVERED phase=%s tx=%s" % (phase, fence["tx_id"]), file=sys.stderr)
                docker.refresh_tags()
                docker.refresh_containers()
                spec, document = _recovered_spec(spec, root, project, docker)
                apply_server_facts(spec, pg)
                prove_one_cluster(pg, spec, recorded)
            pg.spec = spec
            # Every read-only check runs once before the first pull.
            _live_precheck(spec, docker, pg)
            precheck_foundations(spec, root, docker, pg, argv=["update"], dry_run=True, authority_client=lock_client)
            _ensure_candidate_image(spec, docker)
            docker.refresh_tags()
            apply_stage_b_images(spec, docker)
            precheck_foundations(spec, root, docker, pg, argv=["update"], dry_run=False,
                                 held_lock=lock, authority_client=lock_client)
            stage_started = True
            pg.use_controller(spec["mega2_database"])
            stage = run_stage_a(spec, root, docker, pg)
            spec = stage["spec"]
            enter_stage_b(spec, root, docker, pg)
            prepare_commit(spec, root, docker, pg)
            result = commit_writes_open(spec, root, docker, pg)
        if not result.get("unlocked"):
            raise UpdateError("UPDATE_PRECHECK_FAILED", "writes-open did not unlock")
    except Exception as exc:
        undo = _rollback_failed_update(spec, root, docker, pg) if stage_started else None
        code = getattr(exc, "code", None) or "UPDATE_PRECHECK_FAILED"
        return refuse(code, _failure_text(str(exc), undo))
    finally:
        closer = getattr(pg, "close", None)
        if callable(closer):
            closer()
        if lock is not None and lock_client is not None:
            try:
                _manifest().release_lock(lock, lock_client)
            except Exception:
                pass
    print(json.dumps({"updated": True, "generation": result.get("generation"), "unlocked": result.get("unlocked")}, sort_keys=True))
    return 0



class LockError(RuntimeError):
    """A project dual lock could not be acquired."""

    def __init__(self, code, message=""):
        super().__init__(message or code)
        self.code = code
        self.message = message or code

    def as_dict(self):
        return {"error": {"code": self.code, "message": self.message}}


def state_root_candidates(env=None, home=None):
    """Every `$XDG` / `$HOME` / `MEGA2_DEPLOY_DIR` secrets directory, deduplicated."""
    environ = os.environ if env is None else env
    home_path = Path(str(home or environ.get("HOME") or "~")).expanduser()
    roots = []

    def add(path):
        candidate = Path(str(path)).expanduser()
        if candidate not in roots:
            roots.append(candidate)

    deploy_dir = environ.get("MEGA2_DEPLOY_DIR")
    if deploy_dir:
        add(Path(deploy_dir) / "secrets")
    xdg = environ.get("XDG_CONFIG_HOME")
    if xdg:
        add(Path(xdg) / "mega2" / "secrets")
    add(home_path / ".mega2" / "secrets")
    return roots


def authority_root_candidates(project, *, env=None, home=None):
    """The candidate `$AUTHORITY_ROOT` directories for one project."""
    return [root / str(project) for root in state_root_candidates(env=env, home=home)]


def dual_lock_names(project):
    """The two project lock file names that must both be held."""
    return ["mega2-lock-%s.lock" % project, "mega2-auth-%s.lock" % project]


def acquire_dual_lock(project, *, authority_root, token=None):
    """Hold both project locks under one authority root with `flock(LOCK_EX|LOCK_NB)`."""
    root = Path(str(authority_root))
    root.mkdir(parents=True, exist_ok=True)
    os.chmod(str(root), 0o700)
    token = token or os.urandom(16).hex()
    handles = []
    try:
        for name in dual_lock_names(project):
            path = root / name
            try:
                fd = os.open(str(path), os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
            except OSError as exc:
                raise LockError("AUTHORITY_LOCK_BUSY", "project lock %s could not be opened: %s" % (name, exc)) from exc
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                os.close(fd)
                raise LockError("AUTHORITY_LOCK_BUSY", "project lock %s is not a regular file" % name)
            handles.append({"name": name, "path": str(path), "fd": fd})
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise LockError("AUTHORITY_LOCK_BUSY", "project lock %s is held: %s" % (name, exc)) from exc
            os.ftruncate(fd, 0)
            os.write(fd, (token + "\n").encode("ascii"))
            os.fsync(fd)
    except BaseException:
        release_dual_lock({"project": project, "locks": handles})
        raise
    return {"project": project, "authority_root": str(root), "token": token, "locks": handles}


def release_dual_lock(handle):
    """Release every fd of one dual lock handle, tolerating a partial acquisition."""
    released = []
    for entry in reversed(list((handle or {}).get("locks") or ())):
        fd = entry.get("fd")
        if fd is None:
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass
        entry["fd"] = None
        released.append(entry.get("name"))
    return {"released": released}


def lock_all_state_roots(project, *, env=None, home=None, token=None, extra_roots=(), create=True):
    """Hold the project dual lock in every candidate state root."""
    roots = authority_root_candidates(project, env=env, home=home)
    extras = [Path(str(extra)) for extra in (extra_roots or ())]
    for extra in extras:
        if extra not in roots:
            roots.append(extra)
    if not create:
        kept = []
        for root in roots:
            if Path(root).exists() or Path(root) in extras:
                kept.append(root)
        roots = kept
    token = token or os.urandom(16).hex()
    acquired = []
    try:
        for root in roots:
            acquired.append(acquire_dual_lock(project, authority_root=root, token=token))
    except BaseException:
        for handle in reversed(acquired):
            release_dual_lock(handle)
        raise
    return {
        "project": project,
        "token": token,
        "roots": [str(root) for root in roots],
        "handles": acquired,
    }


def release_all_state_roots(locks):
    """Release every per-root dual lock acquired by `lock_all_state_roots`."""
    released = []
    for handle in reversed(list((locks or {}).get("handles") or ())):
        released.extend(release_dual_lock(handle)["released"])
    return {"released": released}

if __name__ == "__main__":
    raise SystemExit(main())
