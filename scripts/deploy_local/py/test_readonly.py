"""Read-only whitelist suite for `deploy-local.sh test --mode=read-only`.

Every HTTP probe goes through ReadOnlyClient, which refuses any method outside
the whitelist and refuses redirects. Row-growth checks do not call the
unregistered listings `/api/v1/repos`, `/api/v1/users`, `/api/v1/refs` or
`/api/v1/tombstones`. Those facts are read from a complete snapshot of the
real tables `git_repo`, `access_token`, `ssh_keys`, `mega_refs` and
`mega_ref_tombstones`. Post-run comparison keeps only rows inside the shared
test scope so concurrent foreign writes do not fail the run.
"""
from __future__ import annotations

import copy
import hashlib
import importlib
import json
import os
import re
import socket
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

READ_ONLY_METHODS = ("GET", "HEAD", "OPTIONS")
GIT_PROTOCOL_HEADER = "Git-Protocol"
GIT_PROTOCOL_V2 = "version=2"
HEALTH_PATH = "/api/v1/status"
OPENAPI_PATH = "/api/openapi.json"
TRACES_PATH = "/api/v1/traces/capabilities"
PAGE_LIMIT = 200
MAX_PAGES = 10000
EXTERNAL_SKIP_REASON = "access-local"
EXTERNAL_WEB_SKIP_REASON = "storage-only-no-web"

_REF_LINE = re.compile(rb"^[0-9a-f]{40,64} [^\s]+")
_SERVICE_LINE = re.compile(rb"^# service=")
_CAPABILITY_LINE = re.compile(rb"^[A-Za-z0-9][A-Za-z0-9._-]*(?:=[\x01-\x09\x0b-\xff]+)?$")
_LIBPQ_QUERY = {
    "sslmode": "PGSSLMODE",
    "sslrootcert": "PGSSLROOTCERT",
    "sslcert": "PGSSLCERT",
    "sslkey": "PGSSLKEY",
    "application_name": "PGAPPNAME",
    "connect_timeout": "PGCONNECT_TIMEOUT",
    "channel_binding": "PGCHANNELBINDING",
    "target_session_attrs": "PGTARGETSESSIONATTRS",
}


class ProbeError(AssertionError):
    """A read-only probe failed with a stable code."""

    def __init__(self, code, message):
        super().__init__(code + ": " + message)
        self.code = code
        self.message = message


class WriteAttempt(RuntimeError):
    """A probe tried to leave the read-only method whitelist."""

    def __init__(self, method, path):
        super().__init__("read-only probe refused " + method + " " + path)
        self.method = method
        self.path = path
        self.code = "READ_ONLY_WRITE_REFUSED"


class Response:
    def __init__(self, status, headers=None, body=b""):
        self.status = int(status)
        self.headers = dict(headers or {})
        self.body = bytes(body) if isinstance(body, (bytes, bytearray)) else str(body).encode("utf-8")

    @property
    def text(self):
        return self.body.decode("utf-8", "replace")

    def json(self):
        return json.loads(self.text or "null")


@dataclass(frozen=True)
class ReadOnlyCase:
    case: str
    group: str
    module: str
    title: str
    run: object
    skip_reason: str = ""


def as_response(raw):
    if isinstance(raw, Response):
        return raw
    if isinstance(raw, dict):
        return Response(raw.get("status", 0), raw.get("headers"), raw.get("body", b""))
    raise TypeError("transport returned an unsupported response value")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ProbeError("REDIRECT_REFUSED", "read-only probe refused redirect " + str(code))


class ReadOnlyClient:
    """HTTP client restricted to the read-only method whitelist."""

    def __init__(self, transport, base_url="", headers=None):
        if not callable(transport):
            raise ValueError("transport must be callable")
        self.transport = transport
        self.base_url = str(base_url or "").rstrip("/")
        self.headers = dict(headers or {})
        self.write_attempts = []
        self.log = []

    def request(self, method, path, headers=None, body=None):
        verb = str(method).upper()
        if verb not in READ_ONLY_METHODS:
            self.write_attempts.append((verb, path))
            raise WriteAttempt(verb, path)
        merged = dict(self.headers)
        merged.update(headers or {})
        response = as_response(self.transport(verb, self.base_url + path, merged, body))
        self.log.append((verb, path))
        if response.status in (301, 302, 303, 307, 308):
            raise ProbeError("REDIRECT_REFUSED", "read-only probe refused redirect " + str(response.status))
        return response

    def assert_read_only(self):
        if self.write_attempts:
            verb, path = self.write_attempts[0]
            raise AssertionError("read-only probe attempted " + verb + " " + path)


def http_transport(timeout=10):
    """Default transport. Redirects are refused rather than followed."""
    opener = urllib.request.build_opener(_NoRedirect)

    def send(method, url, headers, body):
        request = urllib.request.Request(url, data=body, headers=dict(headers), method=method)
        try:
            with opener.open(request, timeout=timeout) as response:
                return Response(response.status, dict(response.headers), response.read())
        except urllib.error.HTTPError as exc:
            return Response(exc.code, dict(exc.headers or {}), exc.read())
        except ProbeError:
            raise

    return send


def auth_headers(plan):
    token = (plan.get("auth") or {}).get("token")
    return {"Authorization": "Bearer " + token} if token else {}


def core_target(plan):
    target = (plan.get("targets") or {}).get("core")
    if not target:
        raise ProbeError("CORE_TARGET_REQUIRED", "effective configuration did not resolve a core URL")
    return target


def client_for(plan, transport=None):
    return ReadOnlyClient(transport or http_transport(), core_target(plan), auth_headers(plan))


def require_status(response, expected):
    if response.status != expected:
        raise AssertionError("unexpected status " + str(response.status) + ", expected " + str(expected))
    return response


def pkt_lines(body):
    """Decode Git pkt-line framing. The body must end on a packet boundary."""
    packets = []
    index = 0
    saw_flush = False
    while index < len(body):
        if index + 4 > len(body):
            raise AssertionError("truncated pkt-line header")
        try:
            size = int(body[index:index + 4].decode("ascii"), 16)
        except (UnicodeDecodeError, ValueError):
            raise AssertionError("malformed pkt-line header")
        if size == 0:
            packets.append(None)
            index += 4
            saw_flush = True
            continue
        if size < 4 or index + size > len(body):
            raise AssertionError("truncated pkt-line payload")
        packets.append(body[index + 4:index + size].rstrip(b"\n"))
        index += size
    if index != len(body):
        raise AssertionError("trailing pkt-line data")
    if not saw_flush or packets[-1] is not None:
        raise AssertionError("capability advertisement is missing the final flush")
    return packets


def check_capability_advertisement(body):
    """A pure v2 advertisement is one section: version 2, capabilities, one final flush.

    An early flush is a second message and is rejected. Ref lines and the v1
    service header are rejected.
    """
    framed = pkt_lines(body)
    if not framed or framed[-1] is not None:
        raise AssertionError("capability advertisement is missing the final flush")
    if framed.count(None) != 1:
        raise AssertionError("capability advertisement must contain exactly one flush")
    packets = [item for item in framed if item is not None]
    if not packets:
        raise AssertionError("empty capability advertisement")
    if packets[0] != b"version 2":
        raise AssertionError("first packet is not version 2")
    capabilities = packets[1:]
    if not capabilities:
        raise AssertionError("capability advertisement is missing capability lines")
    if any(_SERVICE_LINE.match(item) for item in packets):
        raise AssertionError("capability advertisement carried a service header")
    if any(_REF_LINE.match(item) for item in packets):
        raise AssertionError("capability advertisement carried ref lines")
    if any(not _CAPABILITY_LINE.match(item) for item in capabilities):
        raise AssertionError("capability advertisement carried a malformed capability line")
    return packets


def _usable_identity(value):
    return isinstance(value, str) and bool(value.strip())


def row_identity(kind, row):
    """Return a usable identity, or refuse a row whose ownership cannot be known."""
    if not isinstance(row, dict):
        raise ProbeError("LISTING_INCOMPLETE", kind + " row is not an object")
    if kind in ("refs", "tombstones"):
        path = row.get("path")
        ref_name = row.get("ref_name", row.get("ref"))
        if not _usable_identity(path) or not _usable_identity(ref_name):
            raise ProbeError("LISTING_INCOMPLETE", kind + " row is missing a usable path or ref_name")
        return path + "\0" + ref_name
    if kind == "users":
        username = row.get("username")
        if username in (None, ""):
            username = row.get("name")
        if not _usable_identity(username):
            raise ProbeError("LISTING_INCOMPLETE", "users row is missing a usable username")
        return username
    if kind == "repos":
        repo_path = row.get("repo_path")
        if repo_path in (None, ""):
            repo_path = row.get("name")
        if not _usable_identity(repo_path):
            raise ProbeError("LISTING_INCOMPLETE", "repos row is missing a usable repo_path")
        return repo_path
    raise ProbeError("LISTING_INCOMPLETE", kind + " row cannot be classified")


def digest_rows(kind, rows):
    identities = sorted(row_identity(kind, row) for row in rows)
    blob = json.dumps(identities, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest(), identities


def collect_pages(fetch):
    """Read every page. Only ``complete: true`` with no next is a terminal page."""
    rows = []
    cursor = None
    seen = set()
    for _ in range(MAX_PAGES):
        page = fetch(cursor, PAGE_LIMIT)
        if not isinstance(page, dict) or "items" not in page or not isinstance(page["items"], list):
            raise ProbeError("LISTING_INCOMPLETE", "listing page is missing an items list")
        rows.extend(page["items"])
        if page.get("complete") is True and page.get("next") in (None, ""):
            return rows
        nxt = page.get("next")
        if not isinstance(nxt, str) or nxt == "":
            raise ProbeError("LISTING_INCOMPLETE", "listing page is not a proven terminal page")
        if nxt in seen:
            raise ProbeError("LISTING_CURSOR_STALLED", "listing cursor did not advance")
        seen.add(nxt)
        cursor = nxt
    raise ProbeError("LISTING_INCOMPLETE", "listing exceeded the page budget")


def _snapshot_source(plan, transport):
    if transport is not None:
        source = getattr(transport, "snapshot", None)
        if callable(source):
            return source
    return plan.get("snapshot")


def capture_snapshot(plan, transport=None):
    """Return a complete before/after snapshot. Incomplete evidence fails closed."""
    source = _snapshot_source(plan, transport)
    if not callable(source):
        raise ProbeError(
            "SNAPSHOT_SOURCE_REQUIRED",
            "refs, tombstones, users and repos have no HTTP listing; a complete read-only snapshot is required",
        )
    document = source()
    if not isinstance(document, dict) or document.get("complete") is not True:
        raise ProbeError("LISTING_INCOMPLETE", "snapshot is not a complete listing")
    captured = {"complete": True}
    for kind in ("refs", "tombstones", "users", "repos"):
        rows = document.get(kind)
        if isinstance(rows, dict) and "pages" in rows:
            pages = list(rows["pages"])
            expected = {"n": 0}

            def fetch(cursor, limit, pages=pages, expected=expected, kind=kind):
                try:
                    index = 0 if cursor is None else int(cursor)
                except (TypeError, ValueError):
                    raise ProbeError("LISTING_INCOMPLETE", kind + " page cursor is not a sequence index")
                if index != expected["n"]:
                    raise ProbeError("LISTING_INCOMPLETE", kind + " page was skipped")
                if index >= len(pages):
                    raise ProbeError("LISTING_INCOMPLETE", kind + " page is missing")
                expected["n"] += 1
                return pages[index]

            rows = collect_pages(fetch)
            if expected["n"] != len(pages):
                raise ProbeError("LISTING_INCOMPLETE", kind + " pages were not fully consumed")
        if not isinstance(rows, list):
            raise ProbeError("LISTING_INCOMPLETE", kind + " snapshot is missing items")
        rows = copy.deepcopy(rows)
        seen = [row_identity(kind, row) for row in rows]
        if len(seen) != len(set(seen)):
            raise ProbeError("LISTING_INCOMPLETE", kind + " listing repeats an identity")
        digest, identities = digest_rows(kind, rows)
        declared = document.get(kind + "_count")
        if declared is not None and int(declared) != len(rows):
            raise ProbeError("LISTING_INCOMPLETE", kind + " count does not match the returned rows")
        captured[kind] = {"count": len(rows), "digest": digest, "identities": identities, "rows": rows}
    return captured


def assert_unchanged(before, after, kind):
    left = before[kind]
    right = after[kind]
    if left["count"] != right["count"] or left["digest"] != right["digest"]:
        gained = sorted(set(right["identities"]) - set(left["identities"]))
        raise AssertionError(
            kind + " changed: count " + str(left["count"]) + " -> " + str(right["count"])
            + (", gained " + str(len(gained)) if gained else "")
        )
    return True


GIT_INFO_PATH = "/info/refs?service=git-upload-pack"


def capability_advertisement(client, plan, *, clone=False):
    """One v2 advertisement for the whole run, against the repository root.

    Later cases reuse the cached body so refs and tombstones do not issue
    another GET. Only isolated clones may expose a repository-scoped route
    instead of the ordinary root endpoint.
    """
    cached = plan.get("_git_advertisement")
    if cached is not None:
        if isinstance(cached, Exception):
            raise cached
        return cached
    try:
        headers = {GIT_PROTOCOL_HEADER: GIT_PROTOCOL_V2}
        path = GIT_INFO_PATH
        response = client.request("GET", path, headers=headers)
        if clone and response.status == 404:
            project = urllib.parse.quote(str(plan.get("project") or "project"), safe="")
            path = "/" + project + ".git" + GIT_INFO_PATH
            response = client.request("GET", path, headers=headers)
        require_status(response, 200)
        cached = (response.body, path)
    except Exception as exc:
        plan["_git_advertisement"] = exc
        raise
    plan["_git_advertisement"] = cached
    return cached


def before_run(plan, transport=None):
    """Capture refs, tombstones, users and repos before the first probe."""
    snap = capture_snapshot(plan, transport)
    plan["_baseline"] = snap
    return snap


SNAPSHOT_RESOURCES = ("refs", "tombstones", "users", "repos")


def scope_prefix_of(plan):
    """The shared test namespace. An empty prefix matches nothing and is refused."""
    if not isinstance(plan, dict):
        raise ProbeError("SCOPE_PREFIX_REQUIRED", "a plan is required to name the test scope")
    if "scope_prefix" not in plan or plan.get("scope_prefix") is None:
        prefix = "dltest-"
    else:
        prefix = plan.get("scope_prefix")
    if not isinstance(prefix, str) or not prefix:
        raise ProbeError("SCOPE_PREFIX_REQUIRED", "scope prefix must be a non-empty string")
    return prefix


def _token_owned(value, prefix):
    return isinstance(value, str) and bool(value.strip()) and (value == prefix or value.startswith(prefix))


def _path_owned(path, prefix):
    if not isinstance(path, str) or path == "":
        return False
    return any(_token_owned(part, prefix) for part in path.split("/") if part)


def _ref_leaf_owned(name, prefix):
    if not isinstance(name, str):
        return False
    for head in ("refs/heads/", "refs/tags/"):
        if name.startswith(head):
            return _token_owned(name[len(head):], prefix)
    return False


def is_owned(kind, row, prefix):
    """Own a row only by its designated identity, never by an incidental substring.

    Users match `username`. Repositories match a path segment. Refs and
    tombstones match `refs/heads/<prefix>…` or `refs/tags/<prefix>…`, or a
    repository path segment. A branch named `fix-dltest-parser` and a path
    segment `notdltest-wiki` stay outside the scope. The prefix is the shared
    `dltest-` namespace (or the configured `scope_prefix`), not one run id.
    """
    if not prefix:
        return False
    if not isinstance(row, dict):
        return _token_owned(str(row), prefix)
    if kind in ("refs", "tombstones"):
        ref_name = row.get("ref_name", row.get("ref"))
        if _ref_leaf_owned(ref_name, prefix):
            return True
        return _path_owned(row.get("path"), prefix)
    if kind == "users":
        return _token_owned(row.get("username") or row.get("name") or "", prefix)
    if kind == "repos":
        return _path_owned(row.get("repo_path") or row.get("name") or "", prefix)
    return False


def scope_split(snapshot, prefix):
    owned = {}
    foreign = {}
    for kind in SNAPSHOT_RESOURCES:
        rows = snapshot[kind]["rows"]
        for row in rows:
            row_identity(kind, row)
        owned[kind] = [row for row in rows if is_owned(kind, row, prefix)]
        foreign[kind] = [row for row in rows if not is_owned(kind, row, prefix)]
    return owned, foreign


def reconcile_scope(before, after, prefix, kinds=None):
    """Fail on owned growth or loss. Count only foreign rows that newly appeared."""
    resources = tuple(kinds) if kinds is not None else SNAPSHOT_RESOURCES
    before_owned, before_foreign = scope_split(before, prefix)
    after_owned, after_foreign = scope_split(after, prefix)
    ignored = 0
    problems = []
    for kind in resources:
        before_counts = Counter(row_identity(kind, row) for row in before_owned[kind])
        after_counts = Counter(row_identity(kind, row) for row in after_owned[kind])
        gained = sorted(key for key, count in after_counts.items() if count > before_counts[key])
        lost = sorted(key for key, count in before_counts.items() if count > after_counts[key])
        if gained:
            problems.append(kind + " gained " + str(len(gained)) + " row(s) in the test scope")
        if lost:
            problems.append(kind + " lost " + str(len(lost)) + " row(s) in the test scope")
        before_foreign_ids = Counter(row_identity(kind, row) for row in before_foreign[kind])
        after_foreign_ids = Counter(row_identity(kind, row) for row in after_foreign[kind])
        ignored += sum(
            max(0, after_foreign_ids[key] - before_foreign_ids[key]) for key in after_foreign_ids
        )
    if problems:
        error = AssertionError("; ".join(problems))
        error.ignored = ignored
        raise error
    return ignored


def foreign_ignored(before, after, prefix):
    """Count newly appeared foreign rows without failing on owned changes."""
    _before_owned, before_foreign = scope_split(before, prefix)
    _after_owned, after_foreign = scope_split(after, prefix)
    ignored = 0
    for kind in SNAPSHOT_RESOURCES:
        before_foreign_ids = Counter(row_identity(kind, row) for row in before_foreign[kind])
        after_foreign_ids = Counter(row_identity(kind, row) for row in after_foreign[kind])
        ignored += sum(
            max(0, after_foreign_ids[key] - before_foreign_ids[key]) for key in after_foreign_ids
        )
    return ignored


def after_run(plan, transport, baseline):
    """Reconcile scoped rows after the last probe, including after a failure."""
    current = capture_snapshot(plan, transport)
    ignored = reconcile_scope(baseline, current, scope_prefix_of(plan))
    current["ignored"] = ignored
    return current


def _scoped_case(plan, transport, kinds, probe=None):
    """Compare one probe window, and the run baseline when `before_run` stored it."""
    prefix = scope_prefix_of(plan)
    run_baseline = plan.get("_baseline")
    before = capture_snapshot(plan, transport)
    if probe is not None:
        probe()
    after = capture_snapshot(plan, transport)
    ignored = foreign_ignored(before, after, prefix)
    try:
        reconcile_scope(before, after, prefix, kinds=kinds)
        if run_baseline is not None:
            ignored = max(ignored, foreign_ignored(run_baseline, after, prefix))
            reconcile_scope(run_baseline, after, prefix, kinds=kinds)
    except AssertionError as exc:
        exc.ignored = max(ignored, int(getattr(exc, "ignored", 0) or 0))
        raise
    return {"ignored": ignored}


def _case_health(plan, transport):
    client = client_for(plan, transport)
    response = require_status(client.request("GET", HEALTH_PATH), 200)
    payload = response.json()
    if payload != "http ready":
        raise AssertionError("GET /api/v1/status did not return \"http ready\"")
    client.assert_read_only()


def _case_openapi(plan, transport):
    client = client_for(plan, transport)
    document = require_status(client.request("GET", OPENAPI_PATH), 200).json()
    paths = document.get("paths") if isinstance(document, dict) else None
    if not isinstance(document, dict) or not isinstance(paths, dict):
        raise AssertionError("OpenAPI document is missing a paths object")
    client.assert_read_only()


def _git_advertisement_pair(plan, transport):
    """One snapshot pair around the sole Git advertisement.

    Refs and tombstones reuse both halves, so a row that appears immediately
    after the GET cannot disappear before a later independent window.
    """
    cached = plan.get("_git_snapshot_pair")
    if cached is not None:
        return cached
    before = capture_snapshot(plan, transport)
    client = client_for(plan, transport)
    body, expected = capability_advertisement(client, plan)
    check_capability_advertisement(body)
    after = capture_snapshot(plan, transport)
    pair = {
        "before": before,
        "after": after,
        "body": body,
        "path": expected,
        "log": [entry[1] for entry in client.log],
    }
    plan["_git_snapshot_pair"] = pair
    return pair


def _reconcile_git_window(plan, pair, kinds):
    prefix = scope_prefix_of(plan)
    before = pair["before"]
    after = pair["after"]
    ignored = foreign_ignored(before, after, prefix)
    run_baseline = plan.get("_baseline")
    try:
        reconcile_scope(before, after, prefix, kinds=kinds)
        if run_baseline is not None:
            ignored = max(ignored, foreign_ignored(run_baseline, after, prefix))
            reconcile_scope(run_baseline, after, prefix, kinds=kinds)
    except AssertionError as exc:
        exc.ignored = max(ignored, int(getattr(exc, "ignored", 0) or 0))
        raise
    return {"ignored": ignored}


def _case_repos(plan, transport):
    outcome = _scoped_case(plan, transport, ("repos",))
    client = client_for(plan, transport)
    client.assert_read_only()
    return outcome


def _case_git_capabilities(plan, transport):
    pair = _git_advertisement_pair(plan, transport)
    if pair["log"] != [pair["path"]]:
        raise AssertionError("git probe used an unexpected endpoint")
    if "/" + str(plan.get("project") or "") + "/info/refs" in pair["path"]:
        raise AssertionError("git probe used the compose project name as a repository")


def _case_git_refs(plan, transport):
    return _reconcile_git_window(plan, _git_advertisement_pair(plan, transport), ("refs",))


def _case_git_tombstones(plan, transport):
    return _reconcile_git_window(plan, _git_advertisement_pair(plan, transport), ("tombstones",))


def _case_traces(plan, transport):
    if not auth_headers(plan):
        raise AssertionError("traces capabilities check requires an authorization token")
    client = client_for(plan, transport)
    response = require_status(client.request("GET", TRACES_PATH), 200)
    document = response.json()
    if not isinstance(document, dict):
        raise AssertionError("traces capabilities response is not an object")
    client.assert_read_only()


def _case_user_delta(plan, transport):
    def probe():
        client = client_for(plan, transport)
        require_status(client.request("GET", HEALTH_PATH), 200)
        client.assert_read_only()

    return _scoped_case(plan, transport, ("users",), probe)


def _case_scope_snapshot(plan, transport):
    def probe():
        client = client_for(plan, transport)
        require_status(client.request("GET", HEALTH_PATH), 200)
        client.assert_read_only()

    return _scoped_case(plan, transport, SNAPSHOT_RESOURCES, probe)


def cases(plan):
    """Ordered read-only whitelist for this plan."""
    entries = [
        ReadOnlyCase("http.health", "core.http", "core", "GET /api/v1/status answers 200", _case_health),
        ReadOnlyCase("http.openapi", "core.http", "core", "OpenAPI document stays readable", _case_openapi),
        ReadOnlyCase("api.repos", "core.api", "core", "git_repo snapshot stays readable", _case_repos),
        ReadOnlyCase("git.capabilities", "git.protocol", "git",
                     "Git probe uses the v2 capability advertisement only", _case_git_capabilities),
        ReadOnlyCase("git.refs", "git.protocol", "git",
                     "mega_refs gains no in-scope row while the read-only probes run", _case_git_refs),
        ReadOnlyCase("git.tombstones", "git.protocol", "git",
                     "mega_ref_tombstones gains no in-scope row while the read-only probes run", _case_git_tombstones),
        ReadOnlyCase("scope.user.delta", "scope.users", "core",
                     "user identities gain no in-scope row", _case_user_delta),
        ReadOnlyCase("scope.snapshot", "scope.rows", "core",
                     "post-run snapshot ignores rows outside the test scope", _case_scope_snapshot),
    ]
    traces = ReadOnlyCase(
        "traces.capabilities", "traces.http", "traces",
        "authorized /api/v1/traces/capabilities check", _case_traces,
        "" if plan["features"].get("traces") else "traces-disabled",
    )
    entries.append(traces)
    for name in ("oci", "artifacts", "ssh", "webhook", "gpg", "tokens", "web"):
        if plan["features"].get(name):
            continue
        entries.append(ReadOnlyCase(
            name + ".module", "modules", name,
            name + " stays skipped while the module is disabled",
            _case_health,
            name + "-disabled",
        ))
    entries.extend(external_cases(plan))
    entries.extend(backup_cases(plan))
    return entries


def _backup_module():
    if __package__:
        from . import backup_restore
        return backup_restore
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import backup_restore
    return backup_restore


def _case_backup_archive(plan, transport):
    """Offline archive verification is read-only: it never dials the instance."""
    archive = (plan.get("backup") or {}).get("archive")
    if not archive:
        raise ProbeError(
            "BACKUP_ARCHIVE_UNCONFIGURED",
            "no archive configured for the read-only backup case",
        )
    module = _backup_module()
    record = module.verify_archive(archive)
    module.assert_bundle_kind(record)
    return record


BACKUP_SPECS = (
    ("backup.archive", "backup.archive", "backup",
     "offline archive verification stays read-only", _case_backup_archive),
)


def backup_cases(plan):
    """Offline archive verification, only when an archive path is configured."""
    reason = "" if (plan.get("backup") or {}).get("archive") else "no-archive-configured"
    return [
        ReadOnlyCase(case, group, module, title, run, reason)
        for case, group, module, title, run in BACKUP_SPECS
    ]


def _tls_module():
    """Load tls_gateway in package mode and in script mode."""
    if __package__:
        return importlib.import_module(__package__ + ".tls_gateway")
    scripts = str(Path(__file__).resolve().parents[2])
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    return importlib.import_module("deploy_local.py.tls_gateway")


def _http_transport(transport):
    if transport is None:
        return False
    if callable(getattr(transport, "snapshot", None)):
        return True
    fn = transport if getattr(transport, "__code__", None) is not None else getattr(transport, "__call__", None)
    code = getattr(fn, "__code__", None)
    if code is None:
        return False
    argc = code.co_argcount
    if getattr(transport, "__code__", None) is None:
        argc -= 1
    return argc >= 4


def _tls_connector(plan, transport):
    if plan.get("tls_connector") is not None:
        return plan["tls_connector"]
    if transport is None:
        return None
    nested = getattr(transport, "tls_connector", None)
    if nested is not None:
        return nested
    if _http_transport(transport):
        return None
    return transport


def _effective_gateway_values():
    """Return effective values and whether a saved deploy-state.json was read."""
    scripts = str(Path(__file__).resolve().parents[2])
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    import config_loader
    saved = None
    candidate = config_loader.resolve_saved_state_path()
    if config_loader.saved_state_exists(candidate):
        saved = candidate
    state = config_loader.load_state(saved_path=saved, require_external_secrets=False)
    return dict(state.get("values") or {}), saved is not None


def _authority_root(values):
    explicit = os.environ.get("AUTHORITY_ROOT")
    if explicit:
        return Path(explicit)
    secrets_dir = values.get("paths.secrets_dir")
    if secrets_dir:
        return Path(str(secrets_dir))
    deploy = values.get("deployment.deploy_dir") or os.environ.get("MEGA2_DEPLOY_DIR")
    project = values.get("deployment.project_name") or "mega2"
    if deploy:
        return Path(deploy) / "secrets" / str(project)
    return None


def _discover_ca(values):
    mode = str(values.get("tls.mode") or "auto-ca")
    if mode == "custom":
        ca_file = values.get("tls.ca_file")
        return str(ca_file) if ca_file else None
    root = _authority_root(values)
    if root is None:
        return None
    candidate = root / "ca" / "ca.crt"
    return str(candidate) if candidate.is_file() else None


def _volume_source_for_default_conf(volumes):
    if not isinstance(volumes, list):
        return None
    for vol in volumes:
        source = None
        target = None
        if isinstance(vol, dict):
            source = vol.get("source") or vol.get("src")
            target = vol.get("target") or vol.get("dst") or vol.get("destination")
        elif isinstance(vol, str) and ":/etc/nginx/conf.d/default.conf" in vol:
            source = vol.split(":/etc/nginx/conf.d/default.conf", 1)[0]
            target = "/etc/nginx/conf.d/default.conf"
        if target == "/etc/nginx/conf.d/default.conf" and source:
            path = Path(str(source))
            if path.is_file():
                return path
    return None


def _compose_default_conf(root):
    root = Path(root)
    for name in ("deploy-local.compose.yml", "gateway.json"):
        path = root / name
        if not path.is_file() or path.is_symlink():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        try:
            doc = json.loads(text)
        except ValueError:
            doc = None
        if isinstance(doc, dict):
            services = doc.get("services") if isinstance(doc.get("services"), dict) else doc
            nginx = services.get("nginx") if isinstance(services, dict) else None
            if isinstance(nginx, dict):
                found = _volume_source_for_default_conf(nginx.get("volumes"))
                if found is not None:
                    return found
        for line in text.splitlines():
            stripped = line.strip().strip("-").strip().strip("'\"")
            if "/etc/nginx/conf.d/default.conf" not in stripped:
                continue
            if ":" in stripped:
                source = stripped.split(":/etc/nginx/conf.d/default.conf", 1)[0].strip().strip("'\"")
                candidate = Path(source)
                if candidate.is_file():
                    return candidate
    return None


def _discover_gateway_config(values):
    """Resolve the active gateway default.conf from the live Compose mount."""
    root = _authority_root(values)
    if root is None or not root.is_dir():
        return None
    mounted = _compose_default_conf(root)
    if mounted is not None:
        return mounted
    meta = root / "gateway-meta.json"
    if meta.is_file() and not meta.is_symlink():
        try:
            payload = json.loads(meta.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            payload = None
        if isinstance(payload, dict):
            release = payload.get("gateway_release_dir") or payload.get("release_dir")
            if release:
                candidate = Path(str(release)) / "default.conf"
                if candidate.is_file():
                    return candidate
    direct = root / "default.conf"
    if direct.is_file():
        return direct
    return None


def resolve_gateway(plan):
    """Resolve connect host, SNI, ports, CA and the active gateway config."""
    targets = plan.get("targets") or {}
    host = plan.get("gateway_host") or targets.get("gateway_host")
    ca_file = plan.get("ca_file") or targets.get("ca_file")
    sni = targets.get("gateway_sni")
    host_header = targets.get("gateway_host_header")
    web_port = targets.get("gateway_web") or targets.get("gateway_https")
    object_port = targets.get("gateway_object")
    values = {}
    saved = False
    try:
        values, saved = _effective_gateway_values()
    except Exception:
        values, saved = {}, False
    if not host and saved:
        scope = values.get("access.scope")
        domain = values.get("access.domain")
        bind = values.get("access.bind_ip") or "127.0.0.1"
        connect = "127.0.0.1" if bind in ("", "0.0.0.0") else bind
        if scope == "external" and domain:
            host = connect
            sni = sni or domain
            host_header = host_header or domain
    if not web_port:
        web_port = values.get("ports.gateway_web") or 8443
    if not object_port:
        object_port = values.get("ports.gateway_object") or 10443
    if ca_file is None and saved:
        ca_file = _discover_ca(values)
    if ca_file is None and plan.get("state_dir"):
        ca_file = _discover_ca({
            "paths.secrets_dir": plan["state_dir"],
            "tls.mode": values.get("tls.mode") or "auto-ca",
            "tls.ca_file": values.get("tls.ca_file"),
        })
    if not host:
        raise ProbeError("GATEWAY_HOST_REQUIRED", "external probes need an explicit gateway host")
    sni = sni or host
    host_header = host_header or sni
    config = targets.get("gateway_config") or plan.get("gateway_config")
    if not config:
        found = (
            _discover_gateway_config({"paths.secrets_dir": plan["state_dir"]})
            if plan.get("state_dir")
            else None
        )
        if found is None:
            found = _discover_gateway_config(values)
        if found is None and plan.get("project"):
            proj_values = dict(values)
            proj_values["deployment.project_name"] = plan["project"]
            found = _discover_gateway_config(proj_values)
        config = str(found) if found else None
    return {
        "host": str(host),
        "sni": str(sni),
        "host_header": str(host_header),
        "web_port": int(web_port),
        "object_port": int(object_port),
        "ca_file": ca_file,
        "mode": plan.get("mode") or "megaui",
        "gateway_config": config,
    }


def gateway_target(plan):
    target = resolve_gateway(plan)
    return target["host"], target["web_port"]


def _exchange(plan, transport, *, port, path, host_header, server_hostname, ca_file, tls=True):
    target = resolve_gateway(plan)
    send = _tls_connector(plan, transport) or _tls_module().default_connector
    return send(target["host"], port, {
        "path": path,
        "host_header": host_header,
        "server_hostname": server_hostname,
        "ca_file": ca_file,
        "tls": tls,
    })


def _require(condition, message):
    if not condition:
        raise AssertionError(message)


def _tls_port(target):
    return target["object_port"] if target["mode"] == "storage-only" else target["web_port"]


def _host_with_port(target, port):
    header = target["host_header"]
    return header if ":" in header else header + ":" + str(port)


def _web_path(target):
    tls = _tls_module()
    return tls.GATEWAY_HEALTH_PATH if target["mode"] == "storage-only" else tls.GATEWAY_WEB_PATH


def _config_text(target):
    config = target.get("gateway_config")
    if config and Path(config).is_file():
        return Path(config).read_text(encoding="utf-8")
    return None


def _case_external_trust(plan, transport):
    tls = _tls_module()
    target = resolve_gateway(plan)
    port = _tls_port(target)
    path = _web_path(target)
    header = _host_with_port(target, port)
    if target["ca_file"]:
        accepted = _exchange(plan, transport, port=port, path=path, host_header=header,
                             server_hostname=target["sni"], ca_file=target["ca_file"])
        _require(tls._handshake_ok(accepted), "private ca.crt handshake did not succeed")
        system = _exchange(plan, transport, port=port, path=path, host_header=header,
                           server_hostname=target["sni"], ca_file=None)
        refused = system.get("verified") is False and system.get("error") == tls.CERT_VERIFY_FAILED
        accepted_public = tls._handshake_ok(system)
        _require(refused or accepted_public,
                 "system roots neither refused a private CA nor accepted a public CA")
    else:
        accepted = _exchange(plan, transport, port=port, path=path, host_header=header,
                             server_hostname=target["sni"], ca_file=None)
        _require(tls._handshake_ok(accepted),
                 "system trust roots did not accept the gateway certificate")
    if target["mode"] != "storage-only":
        root = _exchange(plan, transport, port=port, path=tls.GATEWAY_WEB_ROOT, host_header=header,
                         server_hostname=target["sni"], ca_file=target["ca_file"])
        _require(tls._handshake_ok(root) and root.get("status") in (200, 302),
                 "verified Web root handshake did not succeed")


def _case_external_san(plan, transport):
    target = resolve_gateway(plan)
    port = _tls_port(target)
    tls = _tls_module()
    path = _web_path(target)
    refused = _exchange(plan, transport, port=port, path=path, host_header="unlisted.invalid",
                        server_hostname="unlisted.invalid", ca_file=target["ca_file"])
    _require(tls._san_refused(refused),
             "strict SAN check did not refuse an unlisted hostname")


def _case_external_wrong_host(plan, transport):
    target = resolve_gateway(plan)
    port = _tls_port(target)
    tls = _tls_module()
    path = _web_path(target)
    result = _exchange(plan, transport, port=port, path=path, host_header="wrong-host.invalid",
                       server_hostname=target["sni"], ca_file=target["ca_file"])
    _require(result.get("verified") is True and result.get("status") == 421,
             "wrong Host header was not answered with 421")


def _host_evidence(plan, result, expected):
    tls = _tls_module()
    target = resolve_gateway(plan)
    ok, reason = tls.host_evidence_verdict(result, expected, _config_text(target))
    _require(ok, reason)


def _case_external_objects(plan, transport):
    tls = _tls_module()
    target = resolve_gateway(plan)
    header = _host_with_port(target, target["object_port"])
    result = _exchange(plan, transport, port=target["object_port"], path=tls.GATEWAY_HEALTH_PATH,
                       host_header=header, server_hostname=target["sni"], ca_file=target["ca_file"])
    _require(result.get("verified") is True and result.get("status") == 200, "object gateway health is not 200")
    _host_evidence(plan, result, header)


def _case_external_plaintext(plan, transport):
    tls = _tls_module()
    target = resolve_gateway(plan)
    port = _tls_port(target)
    path = _web_path(target)
    result = _exchange(plan, transport, port=port, path=path, host_header=_host_with_port(target, port),
                       server_hostname=target["sni"], ca_file=None, tls=False)
    _require(result.get("status") == 400, "plaintext on the TLS listener was not answered with 400")
    ok, reason = tls.plaintext_upstream_verdict(result)
    if ok is False:
        raise AssertionError("plaintext reached the upstream")
    if ok is not True:
        raise AssertionError("upstream plaintext count was not observed")
    return reason


def _case_external_internal(plan, transport):
    tls = _tls_module()
    target = resolve_gateway(plan)
    result = _exchange(plan, transport, port=target["web_port"], path=tls.GATEWAY_INTERNAL_PATH,
                       host_header=_host_with_port(target, target["web_port"]),
                       server_hostname=target["sni"], ca_file=target["ca_file"])
    _require(result.get("verified") is True and result.get("status") == 404,
             "/api/internal did not answer 404 in megaui mode")


EXTERNAL_SPECS = (
    ("external.tls.trust", "external.tls", "configured trust path accepts the gateway certificate", _case_external_trust),
    ("external.tls.san", "external.tls", "strict SAN rejects a host outside the certificate", _case_external_san),
    ("external.tls.wrong_host", "external.tls", "wrong Host header is answered with 421", _case_external_wrong_host),
    ("external.object_gateway", "external.objects", "object gateway health is 200 past the proxy", _case_external_objects),
    ("external.plaintext", "external.tls", "plaintext on the TLS port is answered with 400", _case_external_plaintext),
    ("external.internal_boundary", "external.boundary", "/api/internal answers 404 in megaui mode", _case_external_internal),
)


def external_cases(plan):
    """External TLS group. storage-only skips only the Web vhost row."""
    entries = []
    for case, group, title, run in EXTERNAL_SPECS:
        reason = ""
        if plan.get("access") != "external":
            reason = EXTERNAL_SKIP_REASON
        elif plan.get("mode") == "storage-only" and case == "external.internal_boundary":
            reason = EXTERNAL_WEB_SKIP_REASON
        entries.append(ReadOnlyCase(case, group, "external", title, run, reason))
    return entries


def default_core_target(platform, port):
    host = "127.0.0.1"
    if port is None:
        port = 8000 if platform == "linux" else 9000
    return "http://" + host + ":" + str(int(port))


_SNAPSHOT_SQL = (
    "BEGIN READ ONLY; "
    "SELECT json_build_object("
    "'complete', true, "
    "'repos', COALESCE((SELECT json_agg(json_build_object('repo_path', repo_path, 'repo_name', repo_name)) FROM git_repo), '[]'::json), "
    "'refs', COALESCE((SELECT json_agg(json_build_object('path', path, 'ref_name', ref_name)) FROM mega_refs), '[]'::json), "
    "'tombstones', COALESCE((SELECT json_agg(json_build_object('path', path, 'ref_name', ref_name)) FROM mega_ref_tombstones), '[]'::json), "
    "'users', COALESCE((SELECT json_agg(json_build_object('username', username)) FROM ("
    "SELECT username FROM access_token UNION SELECT username FROM ssh_keys) u), '[]'::json)"
    "); ROLLBACK;"
)


def _runtime_environ(environ):
    return os.environ if environ is None else environ


def _secret_file_value(path, key):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            text = handle.read()
    except OSError:
        return ""
    prefix = key + "="
    for line in text.splitlines():
        if line.startswith(prefix):
            return line.split("=", 1)[1].strip().strip("'\"")
    return ""


def _deploy_secret_path(values, environ, name):
    environ = _runtime_environ(environ)
    deploy = values.get("deployment.deploy_dir") or environ.get("MEGA2_DEPLOY_DIR") or ""
    project = str(values.get("deployment.project_name") or "mega2")
    if not deploy:
        return ""
    return os.path.join(os.path.expanduser(str(deploy)), "secrets", project, name)


def _postgres_password(values, environ):
    environ = _runtime_environ(environ)
    raw = values.get("secrets.postgres_password") or environ.get("PGPASSWORD") or ""
    if isinstance(raw, str) and raw:
        return raw
    path = _deploy_secret_path(values, environ, "postgres.env")
    if not path:
        return ""
    return _secret_file_value(path, "POSTGRES_PASSWORD")


def _dsn_database(url):
    uri = urllib.parse.urlsplit(url)
    return urllib.parse.unquote((uri.path or "").lstrip("/"))


def _provisioned_application_dsn(values, environ):
    path = _deploy_secret_path(values, environ, "mega2.env")
    if not path:
        return ""
    url = _secret_file_value(path, "MEGA_DATABASE__DB_URL")
    if isinstance(url, str) and url.startswith(("postgres://", "postgresql://")):
        return url
    return ""


def resolve_postgres_url(values, environ=None):
    """Bundled or external PostgreSQL URL for the read-only snapshot."""
    values = values or {}
    environ = _runtime_environ(environ)
    if str(values.get("database.mode") or "local") == "external":
        url = values.get("database.external_mega2_url")
        if not (isinstance(url, str) and url.startswith(("postgres://", "postgresql://"))):
            url = _provisioned_application_dsn(values, environ)
        if not (isinstance(url, str) and url.startswith(("postgres://", "postgresql://"))):
            raise ProbeError(
                "SNAPSHOT_SOURCE_REQUIRED",
                "external application database identity cannot be proven",
            )
        database = _dsn_database(url)
        if not database:
            raise ProbeError(
                "SNAPSHOT_SOURCE_REQUIRED",
                "external application database identity cannot be proven",
            )
        admin = values.get("database.external_admin_url")
        if isinstance(admin, str) and admin.startswith(("postgres://", "postgresql://")):
            admin_db = _dsn_database(admin)
            if admin_db and database == admin_db:
                raise ProbeError(
                    "SNAPSHOT_SOURCE_REQUIRED",
                    "external application database identity cannot be proven",
                )
        return url
    password = _postgres_password(values, environ)
    if not password:
        raise ProbeError("SNAPSHOT_SOURCE_REQUIRED", "bundled PostgreSQL password is not available")
    port = values.get("ports.postgres") or 15433
    user = urllib.parse.quote(str(values.get("database.user") or "mega2"), safe="")
    secret = urllib.parse.quote(password, safe="")
    return "postgresql://" + user + ":" + secret + "@127.0.0.1:" + str(int(port)) + "/mega2"


def _libpq_env(url, values, environ):
    uri = urllib.parse.urlsplit(url)
    if uri.scheme not in ("postgres", "postgresql") or not uri.hostname:
        raise ProbeError("SNAPSHOT_SOURCE_REQUIRED", "snapshot URL is not PostgreSQL")
    database = urllib.parse.unquote((uri.path or "/mega2").lstrip("/")) or "mega2"
    runtime = _runtime_environ(environ)
    env = {
        "PATH": runtime.get("PATH", os.environ.get("PATH", "")),
        "PGHOST": uri.hostname,
        "PGPORT": str(uri.port or 5432),
        "PGUSER": urllib.parse.unquote(uri.username or "mega2"),
        "PGPASSWORD": urllib.parse.unquote(uri.password or ""),
        "PGDATABASE": database,
        "PGPASSFILE": os.devnull,
        "PGCONNECT_TIMEOUT": "5",
        "PGCLIENTENCODING": "UTF8",
        "LC_ALL": "C",
    }
    query = urllib.parse.parse_qs(uri.query, keep_blank_values=True)
    for key, env_name in _LIBPQ_QUERY.items():
        if key in query and query[key] and query[key][-1] != "":
            env[env_name] = query[key][-1]
    sslmode = (values or {}).get("database.sslmode")
    if "PGSSLMODE" not in env and isinstance(sslmode, str) and sslmode:
        env["PGSSLMODE"] = sslmode
    if not env["PGPASSWORD"]:
        password = _postgres_password(values or {}, runtime)
        if password:
            env["PGPASSWORD"] = password
    return env, database


def _host_port_published(host, port):
    try:
        with socket.create_connection((host, int(port)), timeout=0.4):
            return True
    except OSError:
        return False


def _decode_snapshot(proc):
    if proc.returncode != 0 or not proc.stdout.strip():
        raise ProbeError("SNAPSHOT_SOURCE_REQUIRED", "read-only snapshot could not be read")
    try:
        document = json.loads(proc.stdout.strip())
    except json.JSONDecodeError as exc:
        raise ProbeError("LISTING_INCOMPLETE", "read-only snapshot was not JSON") from exc
    if not isinstance(document, dict):
        raise ProbeError("LISTING_INCOMPLETE", "read-only snapshot was not an object")
    return document


def _run_psql(argv, env):
    try:
        return subprocess.run(
            argv,
            input=_SNAPSHOT_SQL + "\n",
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
            check=False,
        )
    except FileNotFoundError as exc:
        raise ProbeError("SNAPSHOT_SOURCE_REQUIRED", "psql client is not available") from exc
    except subprocess.TimeoutExpired as exc:
        raise ProbeError("SNAPSHOT_SOURCE_REQUIRED", "read-only snapshot timed out") from exc


def _read_compose_snapshot(values, env, database):
    project = str((values or {}).get("deployment.project_name") or "mega2")
    runtime = {
        "PATH": env.get("PATH", ""),
        "PGPASSWORD": env.get("PGPASSWORD", ""),
        "PGCLIENTENCODING": "UTF8",
        "LC_ALL": "C",
    }
    argv = [
        "docker", "compose", "-p", project, "exec", "-T",
        "-e", "PGPASSWORD",
        "-e", "PGCLIENTENCODING=UTF8",
        "postgres",
        "psql", "-X", "-w", "-qAt", "-v", "ON_ERROR_STOP=1",
        "-U", env.get("PGUSER") or "mega2",
        "-d", database,
    ]
    try:
        proc = subprocess.run(
            argv,
            input=_SNAPSHOT_SQL + "\n",
            capture_output=True,
            text=True,
            env=runtime,
            timeout=30,
            check=False,
        )
    except FileNotFoundError as exc:
        raise ProbeError("SNAPSHOT_SOURCE_REQUIRED", "docker compose is not available") from exc
    except subprocess.TimeoutExpired as exc:
        raise ProbeError("SNAPSHOT_SOURCE_REQUIRED", "read-only snapshot timed out") from exc
    return _decode_snapshot(proc)


def _read_postgres_snapshot(url, values=None, environ=None):
    values = values or {}
    env, database = _libpq_env(url, values, environ)
    local = str(values.get("database.mode") or "local") != "external"
    if local and not _host_port_published(env["PGHOST"], env["PGPORT"]):
        return _read_compose_snapshot(values, env, database)
    proc = _run_psql(["psql", "-X", "-w", "-qAt", "-v", "ON_ERROR_STOP=1"], env)
    return _decode_snapshot(proc)


def snapshot_from_effective(values, environ=None):
    """Callable snapshot source. It fails closed before any HTTP when unset."""
    values = dict(values or {})
    runtime = None if environ is None else dict(environ)

    def source():
        url = resolve_postgres_url(values, runtime)
        return _read_postgres_snapshot(url, values, runtime)

    return source
# Clone liveness probes (DL-47). `verify-clone` runs only these read-only
# cases against the isolated clone, never against the live instance.
# ---------------------------------------------------------------------------

CLONE_CORE_PROBES = ("http.health", "http.openapi", "api.repos", "git.capabilities")
CLONE_LIVE_CORE_TARGET = "http://127.0.0.1:9000"


def _require_clone_probe_target(plan, transport):
    target = str(((plan or {}).get("targets") or {}).get("core") or "").rstrip("/")
    if not target:
        raise ProbeError("CLONE_TARGET_MISSING", "clone probes need a clone-derived core target")
    if target == CLONE_LIVE_CORE_TARGET or target.endswith(":9000"):
        raise ProbeError("CLONE_LIVE_TARGET", "clone probes must not contact the live instance")
    if transport is None:
        raise ProbeError("CLONE_TRANSPORT_REQUIRED", "clone probes require a clone-bound transport")
    return target


def clone_core_probes(plan, transport, *, names=CLONE_CORE_PROBES):
    """Run the four read-only probes against real mega2 routes on the clone."""
    _require_clone_probe_target(plan, transport)
    # A shallow copy of a live plan may carry a cached live response or error.
    plan = dict(plan)
    plan.pop("_git_advertisement", None)
    wanted = list(names)
    client = client_for(plan, transport)
    results = []
    for name in wanted:
        if name == "http.health":
            require_status(client.request("GET", "/api/v1/status"), 200)
        elif name == "http.openapi":
            document = require_status(client.request("GET", "/api/openapi.json"), 200).json()
            if not isinstance(document, dict) or "paths" not in document:
                raise AssertionError("OpenAPI document is missing paths")
        elif name == "api.repos":
            project = str(plan.get("project") or "project")
            require_status(client.request("GET", "/api/v1/repos/%s/artifacts/discovery" % project), 200)
        elif name == "git.capabilities":
            capability_advertisement(client, plan, clone=True)
        else:
            raise ProbeError("CLONE_PROBES_INCOMPLETE", "unknown clone probe %s" % name)
        results.append({"case": name, "group": "clone", "module": "core", "status": "pass"})
    client.assert_read_only()
    return results


def clone_probe_names():
    """The ordered names of the core read-only probes `verify-clone` runs."""
    return list(CLONE_CORE_PROBES)
