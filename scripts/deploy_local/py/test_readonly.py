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
import json
import os
import re
import socket
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from dataclasses import dataclass

READ_ONLY_METHODS = ("GET", "HEAD", "OPTIONS")
GIT_PROTOCOL_HEADER = "Git-Protocol"
GIT_PROTOCOL_V2 = "version=2"
HEALTH_PATH = "/api/v1/status"
OPENAPI_PATH = "/api/openapi.json"
TRACES_PATH = "/api/v1/traces/capabilities"
PAGE_LIMIT = 200
MAX_PAGES = 10000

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
    return isinstance(value, str) and value != ""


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
        if username in (None, ""):
            username = row.get("id")
        if not _usable_identity(username):
            raise ProbeError("LISTING_INCOMPLETE", "users row is missing a usable username")
        return username
    if kind == "repos":
        repo_path = row.get("repo_path")
        if repo_path in (None, ""):
            repo_path = row.get("name")
        if repo_path in (None, ""):
            repo_path = row.get("id")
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


def capability_advertisement(client, plan):
    """One v2 advertisement for the whole run, against the repository root.

    Later cases reuse the cached body so refs and tombstones do not issue
    another GET. The root path is not the Compose project name.
    """
    cached = plan.get("_git_advertisement")
    if cached is not None:
        if isinstance(cached, Exception):
            raise cached
        return cached
    try:
        response = client.request("GET", GIT_INFO_PATH, headers={GIT_PROTOCOL_HEADER: GIT_PROTOCOL_V2})
        require_status(response, 200)
        cached = (response.body, GIT_INFO_PATH)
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
    return isinstance(value, str) and value != "" and (value == prefix or value.startswith(prefix))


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
        "-e", "PGPASSWORD=" + env.get("PGPASSWORD", ""),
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
