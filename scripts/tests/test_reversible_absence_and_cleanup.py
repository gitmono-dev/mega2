import ast
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

SYSTEM_PYTHON = sys.executable
ROOT = Path(__file__).resolve().parents[2]
PY_DIR = Path(__file__).resolve().parents[1] / "deploy_local/py"
sys.path.insert(0, str(PY_DIR))
import test_reversible as rev
import test_runner as runner
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import app

UUID_TOKEN = "550e8400-e29b-41d4-a716-446655440000"
SESSION_COOKIE = "mega_session=dltest-session"
AUTH_TOKEN = "dltest-auth-token"


def common(data):
    return {"req_result": True, "data": data, "err_message": ""}


def listed_mask(token):
    text = str(token)
    if text.isascii() and len(text) >= 32:
        return text[:7] + "-******-" + text[32:]
    return "******"


class NoIdentity:
    def count(self, query):
        return 0


class PagedListing:
    def __init__(self, pages, statuses=None):
        self.pages = pages
        self.statuses = statuses or {}
        self.calls = 0

    def __call__(self, cursor):
        self.calls += 1
        index = 0 if cursor is None else int(cursor)
        following = None if index + 1 >= len(self.pages) else str(index + 1)
        return {"status": self.statuses.get(index, 200), "items": self.pages[index], "next": following}


class LiveState:
    def __init__(self):
        self.tags = []
        self.tokens = []
        self.hooks = []
        self.uploads = {}
        self.calls = []
        self.tag_pages = []
        self.require_tag_path = True
        self.delete_status = {}
        self.hide_created_tags = False
        self.keep_deleted_tags = False
        self.page_size = 20


def make_handler(state):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def _body(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            if not raw:
                return None
            return json.loads(raw.decode("utf-8"))

        def _send(self, status, body=None, headers=None):
            payload = b"" if body is None else json.dumps(body).encode("utf-8")
            self.send_response(status)
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if payload:
                self.wfile.write(payload)

        def _page(self, items, query):
            page = int((query.get("page") or ["1"])[0])
            size = int((query.get("per_page") or [str(state.page_size)])[0])
            start = (page - 1) * size
            chunk = items[start:start + size]
            nxt = str(page + 1) if start + size < len(items) else None
            return {"total": len(items), "items": chunk, "next": nxt}

        def do_GET(self):
            parsed = urlparse(self.path)
            query = parse_qs(parsed.query)
            state.calls.append(("GET", self.path, None))
            if parsed.path == "/api/v1/tags/list":
                if state.require_tag_path and (query.get("path") or [""])[0] != "/":
                    self._send(400, common(None))
                    return
                page = int((query.get("page") or ["1"])[0])
                state.tag_pages.append(page)
                rows = [] if state.hide_created_tags else list(state.tags)
                self._send(200, common(self._page(rows, query)))
                return
            if parsed.path == "/api/v1/user/token/list":
                if not self.headers.get("Cookie"):
                    self._send(401, {"error": "session required"})
                    return
                self._send(200, common(list(state.tokens)))
                return
            if parsed.path == "/api/v1/webhooks":
                self._send(200, common(self._page(list(state.hooks), query)))
                return
            if parsed.path == "/api/v1/user/ssh/list":
                self._send(200, common([]))
                return
            self._send(404, {"error": "missing"})

        def do_POST(self):
            parsed = urlparse(self.path)
            body = self._body()
            state.calls.append(("POST", parsed.path, body))
            if parsed.path == "/api/v1/tags":
                name = (body or {}).get("name")
                state.tags.append({"name": name})
                self._send(200, common({"name": name}))
                return
            if parsed.path == "/api/v1/user/token/generate":
                if not self.headers.get("Cookie"):
                    self._send(401, {"error": "session required"})
                    return
                state.tokens.append({"id": 4242, "token": listed_mask(UUID_TOKEN)})
                self._send(200, common(UUID_TOKEN))
                return
            if parsed.path == "/api/v1/webhooks":
                state.hooks.append({"id": 11})
                self._send(200, common({"id": 11, "target_url": (body or {}).get("target_url"), "active": False}))
                return
            if parsed.path == "/v2/project/blobs/uploads/":
                state.uploads["dltest-upload-uuid"] = True
                self._send(202, None, {
                    "Docker-Upload-UUID": "dltest-upload-uuid",
                    "Location": "/v2/project/blobs/uploads/dltest-upload-uuid",
                })
                return
            self._send(404, {"error": "missing"})

        def do_DELETE(self):
            parsed = urlparse(self.path)
            state.calls.append(("DELETE", parsed.path, None))
            forced = state.delete_status.get(parsed.path)
            if forced is not None:
                self._send(forced, common(None) if forced != 204 else None)
                return
            if parsed.path.startswith("/api/v1/tags/"):
                name = parsed.path.rsplit("/", 1)[-1]
                if not state.keep_deleted_tags:
                    state.tags = [row for row in state.tags if row["name"] != name]
                self._send(200, common({"name": name}))
                return
            if parsed.path == "/api/v1/user/token/4242":
                if not self.headers.get("Cookie"):
                    self._send(401, {"error": "session required"})
                    return
                state.tokens = []
                self._send(200, common(None))
                return
            if parsed.path == "/api/v1/webhooks/11":
                state.hooks = []
                self._send(200, common(None))
                return
            if parsed.path == "/v2/project/blobs/uploads/dltest-upload-uuid":
                state.uploads.pop("dltest-upload-uuid", None)
                self._send(204, None)
                return
            self._send(404, common(None))

    return Handler


class LiveServer:
    def __init__(self, state=None):
        self.state = state or LiveState()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.state))
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def core(self):
        host, port = self.httpd.server_address
        return "http://%s:%s" % (host, port)

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


class AbsenceTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="dltest-probe-")
        os.chmod(self.root, 0o700)
        self.servers = []
        rev.clear_secrets()

    def tearDown(self):
        for server in self.servers:
            server.close()
        shutil.rmtree(self.root, ignore_errors=True)
        rev.clear_secrets()

    def start_server(self, state=None):
        server = LiveServer(state)
        self.servers.append(server)
        return server

    def make_plan(self, core="http://127.0.0.1:9000"):
        return runner.plan_from_config({
            "mode": "megaui",
            "access": "local",
            "features": {"traces": False, "oci": True, "ssh": False, "gpg": False, "tokens": True},
            "targets": {"core": core, "intent_root": self.root},
            "project": "project",
            "auth": {"token": AUTH_TOKEN, "cookie": SESSION_COOKIE, "admin": True},
            "state_dir": self.root,
        })

    def write_config(self, core):
        path = Path(self.root, "plan.json")
        path.write_text(json.dumps({
            "mode": "megaui",
            "access": "local",
            "features": {"oci": True, "tokens": True},
            "targets": {"core": core, "intent_root": self.root},
            "project": "project",
            "auth": {"token": AUTH_TOKEN, "cookie": SESSION_COOKIE, "admin": True},
            "state_dir": self.root,
        }), encoding="utf-8")
        return path

    def test_dl57_independent_probe_builds_filtered_read_only_sql(self):
        query = rev.build_absence_query(
            "gpg_key",
            {"user_id": "dltest-user", "key_id": "dltest-gpg-1", "fingerprint": "dltest-fp"},
        )
        self.assertIn("FROM gpg_key", query.sql)
        self.assertIn("user_id = %(user_id)s", query.sql)
        self.assertIn("key_id = %(key_id)s", query.sql)
        self.assertIn("fingerprint = %(fingerprint)s", query.sql)
        self.assertTrue(query.sql.startswith("SELECT count(*)"))
        for keyword in ("INSERT", "UPDATE", "DELETE", "ALTER", "DROP", "TRUNCATE"):
            self.assertNotIn(keyword, query.sql.upper())
        self.assertEqual(query.params["fingerprint"], "dltest-fp")
        with self.assertRaises(rev.ModeGateError) as missing:
            rev.build_absence_query("gpg_key", {"user_id": "dltest-user"})
        self.assertEqual(missing.exception.code, "PROBE_LOCATOR_REQUIRED")
        with self.assertRaises(rev.ModeGateError) as unknown:
            rev.build_absence_query("project", {"id": 1})
        self.assertEqual(unknown.exception.code, "PROBE_RESOURCE_UNKNOWN")
        reader = rev.RowReader("mega2", "instance-a", 0)
        result = rev.independent_probe("gpg_key", rev.GPG_TARGET, reader=reader, expected_identity=rev.GPG_IDENTITY)
        self.assertEqual(result["state"], rev.VERIFIED_ABSENT)
        self.assertEqual(result["count"], 0)
        self.assertEqual(len(reader.queries), 1)
        self.assertEqual(set(rev.TABLE_PROBES), {"gpg_key", "oci_upload"})
        self.assertEqual(rev.TABLE_PROBES["oci_upload"]["filters"], ("uuid", "repo_name"))
        self.assertEqual(rev.TABLE_PROBES["gpg_key"]["filters"], ("user_id", "key_id", "fingerprint"))
        with self.assertRaises(rev.ModeGateError) as writable:
            rev.independent_probe(
                "gpg_key", rev.GPG_TARGET, reader=reader, expected_identity=rev.GPG_IDENTITY, read_only=False,
            )
        self.assertEqual(writable.exception.code, "PROBE_READ_ONLY_REQUIRED")
        upload = rev.build_absence_query("oci_upload", {"uuid": "u-1", "repo_name": "project"})
        self.assertIn("FROM oci_upload", upload.sql)
        self.assertIn("repo_name = %(repo_name)s", upload.sql)

    def test_dl57_pre_delete_visibility_requires_present_row(self):
        visible = rev.RowReader("mega2", "instance-a", 1)
        result = rev.pre_delete_visibility("gpg_key", rev.GPG_TARGET, reader=visible, expected_identity=rev.GPG_IDENTITY)
        self.assertEqual(result["state"], "PRESENT")
        self.assertEqual(result["count"], 1)
        absent = rev.RowReader("mega2", "instance-a", 0)
        with self.assertRaises(AssertionError):
            rev.pre_delete_visibility("gpg_key", rev.GPG_TARGET, reader=absent, expected_identity=rev.GPG_IDENTITY)
        negative = rev.RowReader("mega2", "instance-a", -1)
        degraded = rev.independent_probe("gpg_key", rev.GPG_TARGET, reader=negative, expected_identity=rev.GPG_IDENTITY)
        self.assertEqual(degraded["state"], rev.UNVERIFIED_MANUAL_CHECK)
        with self.assertRaises(AssertionError):
            rev.pre_delete_visibility("gpg_key", rev.GPG_TARGET, reader=negative, expected_identity=rev.GPG_IDENTITY)

    def test_dl57_missing_credentials_and_failures_degrade(self):
        expected = rev.GPG_IDENTITY

        def failing(query):
            raise RuntimeError("query failed")

        cases = {
            "missing-credential": rev.independent_probe("gpg_key", rev.GPG_TARGET, reader=None, expected_identity=expected),
            "query-failed": rev.independent_probe(
                "gpg_key", rev.GPG_TARGET, reader=rev.RowReader("mega2", "instance-a", failing), expected_identity=expected),
            "wrong-database": rev.independent_probe(
                "gpg_key", rev.GPG_TARGET, reader=rev.RowReader("otherdb", "instance-a", 0), expected_identity=expected),
            "same-name-other-instance": rev.independent_probe(
                "gpg_key", rev.GPG_TARGET, reader=rev.RowReader("mega2", "instance-b", 0), expected_identity=expected),
            "no-identity": rev.independent_probe(
                "gpg_key", rev.GPG_TARGET, reader=NoIdentity(), expected_identity=expected),
            "non-integer-count": rev.independent_probe(
                "gpg_key", rev.GPG_TARGET, reader=rev.RowReader("mega2", "instance-a", "many"), expected_identity=expected),
            "other-host": rev.independent_probe(
                "gpg_key", rev.GPG_TARGET, reader=rev.RowReader("mega2", "instance-a", 0, host="db-b.local"),
                expected_identity=rev.DatabaseIdentity("mega2", "instance-a", "db.local")),
            "missing-expected": rev.independent_probe(
                "gpg_key", rev.GPG_TARGET, reader=rev.RowReader("mega2", "instance-a", 0), expected_identity=None),
        }
        for name, result in cases.items():
            self.assertEqual(result["state"], rev.UNVERIFIED_MANUAL_CHECK, name)
            self.assertTrue(result["reason"], name)
        self.assertEqual(cases["same-name-other-instance"]["reason"], "same-name-other-instance")
        self.assertEqual(cases["wrong-database"]["reason"], "wrong-database")
        self.assertEqual(cases["missing-expected"]["reason"], "missing-expected-identity")
        other = rev.RowReader("mega2", "instance-b", 0, host="db-b")
        overridden = rev.independent_probe(
            "gpg_key", rev.GPG_TARGET, reader=other, identity=rev.GPG_IDENTITY, expected_identity=rev.GPG_IDENTITY)
        self.assertEqual(overridden["state"], rev.UNVERIFIED_MANUAL_CHECK)
        self.assertEqual(overridden["reason"], "contradictory-identity")
        self.assertEqual(rev._case_probe_absence(self.make_plan(), None)["state"], rev.UNVERIFIED_MANUAL_CHECK)

        server = self.start_server()
        counts = iter([1, 0])
        transport = {
            "http": runner.default_transport(self.make_plan(server.core)),
            "reader": rev.RowReader("otherdb", "other-instance", lambda query: next(counts), "other-host"),
            "intent_root": self.root,
        }
        outcome = rev._case_oci_upload(self.make_plan(server.core), transport)
        self.assertEqual(outcome["status"], 204)
        self.assertEqual(outcome["state"], rev.UNVERIFIED_MANUAL_CHECK)
        self.assertNotEqual(outcome["state"], rev.VERIFIED_ABSENT)

    def test_dl57_listing_pages_bounded_and_cursor_terminated(self):
        self.assertEqual(rev.MAX_PROBE_PAGES, 100)
        listing = PagedListing([[], [{"name": "other"}], []])
        report = rev.verify_absent_in_listing(listing, match=rev.listing_match("tag", {"name": "dltest-x"}))
        self.assertEqual(report["state"], rev.VERIFIED_ABSENT)
        self.assertEqual(report["pages"], 3)
        self.assertEqual(listing.calls, 3)
        present = rev.verify_absent_in_listing(
            PagedListing([[{"id": 3}], [{"id": 7}]]),
            match=rev.listing_match("webhook", {"id": 7}))
        self.assertEqual(present["state"], rev.RESIDUE_DETECTED)
        token = rev.verify_absent_in_listing(
            PagedListing([[{"id": 4242}]]), match=rev.listing_match("access_token", {"id": 4242}))
        self.assertEqual(token["state"], rev.RESIDUE_DETECTED)
        ssh = rev.verify_absent_in_listing(
            PagedListing([[{"finger": "SHA256:dltest"}]]),
            match=rev.listing_match("ssh_key", {"fingerprint": "SHA256:dltest"}))
        self.assertEqual(ssh["state"], rev.RESIDUE_DETECTED)
        with self.assertRaises(AssertionError):
            rev.verify_absent_in_listing(PagedListing([[], []], {1: 500}), match=lambda item: False)
        with self.assertRaises(AssertionError):
            rev.verify_absent_in_listing(PagedListing([[]], {0: 302}), match=lambda item: False)
        with self.assertRaises(AssertionError) as cursor:
            rev.verify_absent_in_listing(lambda cursor: {"status": 200, "items": [], "next": "same"},
                                         match=lambda item: False)
        self.assertEqual(str(cursor.exception), "cursor did not advance")
        with self.assertRaises(AssertionError) as decoded:
            rev.verify_absent_in_listing(lambda cursor: {"status": 200, "items": {"id": 7}, "next": None},
                                         match=lambda item: False)
        self.assertIn("not a list", str(decoded.exception))
        with self.assertRaises(AssertionError):
            rev.verify_absent_in_listing(
                lambda cursor: {"status": 200, "items": [{"id": "11"}], "next": None, "complete": True},
                match=rev.listing_match("webhook", {"id": 11}),
            )
        truncated = [{"name": "n" + str(index)} for index in range(rev.LISTING_PAGE_SIZE)]
        with self.assertRaises(AssertionError):
            rev.verify_absent_in_listing(
                lambda cursor: {"status": 200, "items": truncated, "next": None},
                match=lambda item: False,
            )
        with self.assertRaises(AssertionError):
            rev.verify_absent_in_listing(PagedListing([[] for _ in range(rev.MAX_PROBE_PAGES + 2)]),
                                         match=lambda item: False)
        with self.assertRaises(rev.ModeGateError) as bound:
            rev.verify_absent_in_listing(PagedListing([[]]), match=lambda item: False,
                                         max_pages=rev.MAX_PROBE_PAGES + 1)
        self.assertEqual(bound.exception.code, "PROBE_PAGE_BOUND")
        outcome = rev._case_listing_pagination(self.make_plan(), None)
        self.assertEqual(outcome["state"], rev.VERIFIED_ABSENT)

        pages = {"n": 0}

        def fetch(cursor):
            pages["n"] += 1
            if cursor is None:
                return {"status": 200, "items": [{"id": 100 + index} for index in range(20)], "next": "2", "total": 21}
            return {"status": 200, "items": [{"id": 11}], "next": None, "total": 21}

        surviving = rev.verify_absent_in_listing(fetch, match=rev.listing_match("webhook", {"id": 11}))
        self.assertEqual(surviving["state"], rev.RESIDUE_DETECTED)
        self.assertEqual(pages["n"], 2)

    def test_dl57_http_listing_requests_page_two_and_tag_path(self):
        state = LiveState()
        state.page_size = 20
        for index in range(20):
            state.tags.append({"name": "foreign-" + str(index)})
        server = self.start_server(state)
        plan = self.make_plan(server.core)
        transport = {
            "http": runner.default_transport(plan),
            "verify_listing": True,
            "intent_root": self.root,
        }
        outcome = rev._case_tag_delete(plan, transport)
        self.assertEqual(outcome["status"], 200)
        self.assertEqual(outcome["state"], rev.VERIFIED_ABSENT)
        self.assertIn(2, state.tag_pages)
        self.assertTrue(any("path=/" in path for method, path, _body in state.calls if method == "GET"))
        self.assertEqual([row["name"] for row in state.tags if str(row["name"]).startswith("dltest-")], [])

        hidden = LiveState()
        hidden.hide_created_tags = True
        hidden_server = self.start_server(hidden)
        hidden_plan = self.make_plan(hidden_server.core)
        hidden_outcome = rev._case_tag_delete(hidden_plan, {
            "http": runner.default_transport(hidden_plan),
            "verify_listing": True,
            "intent_root": self.root,
        })
        self.assertNotEqual(hidden_outcome["state"], rev.VERIFIED_ABSENT)

        kept = LiveState()
        kept.keep_deleted_tags = True
        kept_server = self.start_server(kept)
        kept_plan = self.make_plan(kept_server.core)
        kept_summary = runner.run_mode(kept_plan, "reversible-write", transport={
            "http": runner.default_transport(kept_plan),
            "verify_listing": True,
            "intent_root": self.root,
        })
        tag_row = [row for row in kept_summary["cases"] if row["case"] == "reversible.tag_delete"][0]
        self.assertEqual(tag_row["status"], "fail")
        self.assertEqual(kept_summary["status"], "fail")
        self.assertGreaterEqual(kept_summary.get("residue", 0), 1)

    def test_dl57_listing_runs_after_token_tag_and_webhook_delete(self):
        server = self.start_server()
        plan = self.make_plan(server.core)
        transport = {
            "http": runner.default_transport(plan),
            "verify_listing": True,
            "intent_root": self.root,
        }
        tag = rev._case_tag_delete(plan, transport)
        token = rev._case_access_token(plan, transport)
        hook = rev._case_webhook(plan, transport)
        self.assertEqual(tag["state"], rev.VERIFIED_ABSENT)
        self.assertEqual(token["state"], rev.VERIFIED_ABSENT)
        self.assertEqual(hook["state"], rev.VERIFIED_ABSENT)
        self.assertEqual(token["id"], 4242)
        self.assertEqual(rev.mask_listed_token(UUID_TOKEN), "550e840-******-0000")
        self.assertEqual(server.state.tags, [])
        self.assertEqual(server.state.tokens, [])
        self.assertEqual(server.state.hooks, [])
        cookie_calls = [call for call in server.state.calls if call[0] == "POST" and call[1] == "/api/v1/user/token/generate"]
        self.assertEqual(len(cookie_calls), 1)

    def test_dl57_delete_flow_binds_same_oci_target(self):
        seen = []

        class Switching(rev.RowReader):
            def count(self, query):
                seen.append(dict(query.params))
                return 1 if len(seen) == 1 else 0

        class Residue(rev.RowReader):
            def count(self, query):
                seen.append(dict(query.params))
                return 1

        server = self.start_server()
        plan = self.make_plan(server.core)
        reader = Switching("mega2", "instance-a", 0)
        transport = {
            "http": runner.default_transport(plan),
            "reader": reader,
            "expected": rev.GPG_IDENTITY,
            "intent_root": self.root,
        }
        outcome = rev._case_oci_upload(plan, transport)
        self.assertEqual(outcome["status"], 204)
        self.assertEqual(outcome["state"], rev.VERIFIED_ABSENT)
        self.assertEqual(seen[0]["uuid"], "dltest-upload-uuid")
        self.assertEqual(seen[0]["repo_name"], "project")
        self.assertEqual(seen[1], seen[0])
        self.assertGreaterEqual(len(seen), 2)

        residue_server = self.start_server()
        residue_plan = self.make_plan(residue_server.core)
        residue = rev._case_oci_upload(residue_plan, {
            "http": runner.default_transport(residue_plan),
            "reader": Residue("mega2", "instance-a", 1),
            "expected": rev.GPG_IDENTITY,
            "intent_root": self.root,
        })
        self.assertEqual(residue["state"], rev.RESIDUE_DETECTED)
        self.assertNotEqual(residue["state"], rev.VERIFIED_ABSENT)

        before = rev.pre_delete_visibility(
            "oci_upload", {"uuid": "dltest-upload-uuid", "repo_name": "project"},
            reader=rev.RowReader("mega2", "instance-a", 1), expected_identity=rev.GPG_IDENTITY)
        self.assertEqual(before["count"], 1)

    def test_dl57_report_classifies_three_states(self):
        entries = [
            rev.report_entry("tag", "dltest-tag-1", rev.VERIFIED_ABSENT),
            rev.report_entry("oci_upload", "dltest-upload-1", "SKIP", "oci-disabled"),
            rev.report_entry("gpg_key", "dltest-gpg-1", rev.UNVERIFIED_MANUAL_CHECK, "missing-read-only-credential"),
        ]
        report = rev.build_report(entries)
        self.assertEqual(report["counts"], {rev.VERIFIED_ABSENT: 1, "SKIP": 1, rev.UNVERIFIED_MANUAL_CHECK: 1})
        self.assertFalse(report["complete"])
        self.assertEqual([entry["state"] for entry in report["entries"]],
                         [rev.VERIFIED_ABSENT, "SKIP", rev.UNVERIFIED_MANUAL_CHECK])
        with self.assertRaises(rev.ModeGateError) as unknown:
            rev.report_entry("tag", "dltest-tag-2", "CLEAN")
        self.assertEqual(unknown.exception.code, "REPORT_STATE_UNKNOWN")
        with self.assertRaises(rev.ModeGateError):
            rev.report_entry("tag", "dltest-tag-3", rev.RESIDUE_DETECTED)

        server = self.start_server()
        plan = self.make_plan(server.core)
        counts = {"n": 0}

        def rows(query):
            counts["n"] += 1
            return 1 if counts["n"] % 2 else 0

        summary = runner.run_mode(plan, "reversible-write", transport={
            "http": runner.default_transport(plan),
            "verify_listing": True,
            "reader": rev.RowReader("mega2", "instance-a", rows),
            "expected": rev.GPG_IDENTITY,
            "intent_root": self.root,
        })
        self.assertIn("report", summary)
        self.assertTrue(summary["report"])
        assets = [row["asset"] for row in summary["report"]]
        self.assertTrue(any(str(asset).startswith("dltest-tag-") for asset in assets))
        self.assertTrue(any(str(asset).startswith("dltest-access-token-") for asset in assets))
        self.assertTrue(any(str(asset).startswith("dltest-webhook-") for asset in assets))
        self.assertTrue(any(str(asset).startswith("dltest-oci-upload-") for asset in assets))
        self.assertNotIn("dltest-listing", assets)
        self.assertEqual(summary["report_counts"]["VERIFIED_ABSENT"],
                         sum(1 for row in summary["report"] if row["state"] == rev.VERIFIED_ABSENT))
        self.assertEqual(summary["report_counts"]["SKIP"],
                         sum(1 for row in summary["report"] if row["state"] == "SKIP"))
        self.assertEqual(summary["report_counts"]["UNVERIFIED_MANUAL_CHECK"],
                         sum(1 for row in summary["report"] if row["state"] == rev.UNVERIFIED_MANUAL_CHECK))
        self.assertEqual(sum(summary["report_counts"].values()), len(summary["report"]))
        skipped = [row for row in summary["report"] if row["state"] == "SKIP"]
        self.assertTrue(skipped)
        self.assertGreaterEqual(summary["report_counts"]["VERIFIED_ABSENT"], 1)

    def test_dl57_sigint_cleanup_redeletes_dltest_assets_idempotently(self):
        server = self.start_server()
        plan = self.make_plan(server.core)
        log = rev.IntentLog(self.root)
        first = "dltest-tag-ab404cdef012"
        second = rev.asset_id("webhook")
        server.state.tags.append({"name": first})
        server.state.hooks.append({"id": 11})
        log.record({"asset": first, "resource": "tag", "name": first, "project": "project"})
        log.record({"asset": second, "resource": "webhook", "project": "project"})
        log.append_update({"asset": second, "resource": "webhook", "id": 11, "project": "project"})
        with log.path.open("a", encoding="utf-8") as handle:
            handle.write('{"asset": "other-asset", "resource": "tag"}\n')
        deleter = rev.resource_deleter(plan, runner.default_transport(plan))
        cleanup = rev.SignalCleanup(log, deleter, plan=plan)
        run = cleanup.cleanup("SIGINT")
        self.assertEqual(sorted(run["removed"]), sorted([first, second]))
        self.assertEqual(run["remaining"], [])
        self.assertEqual(server.state.tags, [])
        self.assertEqual(server.state.hooks, [])
        deletes = [path for method, path, _body in server.state.calls if method == "DELETE"]
        self.assertIn("/api/v1/tags/" + first, deletes)
        self.assertIn("/api/v1/webhooks/11", deletes)
        again = rev.SignalCleanup(rev.IntentLog(self.root), deleter, plan=plan)
        second_run = again.cleanup("SIGINT")
        self.assertEqual(second_run["removed"], [])
        self.assertEqual(len([path for method, path, _body in server.state.calls if method == "DELETE"]), 2)

        missing = rev.IntentLog(self.root)
        orphan = rev.asset_id("webhook")
        missing.record({"asset": orphan, "resource": "webhook", "project": "project"})
        unresolved = rev.SignalCleanup(missing, deleter, plan=plan).cleanup("SIGINT")
        self.assertIn(orphan, unresolved["unresolved"])
        self.assertNotIn(orphan, unresolved["removed"])

        config = self.write_config(server.core)
        out = io.StringIO()
        code = runner.main([
            "--signal-cleanup", self.root, "--signal-name", "SIGINT",
            "--config", str(config), "--state-dir", self.root,
        ], stdout=out)
        payload = json.loads(out.getvalue())
        self.assertEqual(code, 2)
        self.assertIn(orphan, payload["unresolved"])

    def test_dl57_cleanup_uses_status_not_error_text(self):
        server = self.start_server()
        plan = self.make_plan(server.core)
        name = "dltest-tag-ab404cdef012"
        server.state.tags.append({"name": name})
        server.state.delete_status["/api/v1/tags/" + name] = 500
        log = rev.IntentLog(self.root)
        log.record({"asset": name, "resource": "tag", "name": name, "project": "project"})
        deleter = rev.resource_deleter(plan, runner.default_transport(plan))
        failed = rev.SignalCleanup(log, deleter, plan=plan).cleanup("SIGINT")
        self.assertEqual(failed["removed"], [])
        self.assertEqual(failed["unresolved"], [name])
        self.assertEqual(server.state.tags, [{"name": name}])
        folded = log.folded_entries()
        self.assertFalse(any(row.get("asset") == name and row.get("done") is True for row in folded))

        gone = "dltest-tag-already-gone"
        log.record({"asset": gone, "resource": "tag", "name": gone, "project": "project"})
        absent = rev.SignalCleanup(log, deleter, plan=plan).cleanup("SIGINT")
        self.assertIn(gone, absent["removed"])

        no_deleter = rev.SignalCleanup(log, None, plan=plan).cleanup("SIGINT")
        self.assertEqual(no_deleter["removed"], [])
        self.assertIn(name, no_deleter["unresolved"])

    def test_dl57_signal_cleanup_refuses_unsafe_journal(self):
        loose = tempfile.mkdtemp(prefix="dltest-loose-cleanup-")
        try:
            os.chmod(loose, 0o755)
            out = io.StringIO()
            code = runner.main(["--signal-cleanup", loose, "--signal-name", "SIGINT"], stdout=out)
            self.assertEqual(code, 2)
            self.assertIn("INTENT_DIR_MODE", out.getvalue())
            os.chmod(loose, 0o777)
            out = io.StringIO()
            code = runner.main(["--signal-cleanup", loose], stdout=out)
            self.assertEqual(code, 2)
        finally:
            os.chmod(loose, 0o700)
            shutil.rmtree(loose, ignore_errors=True)
        target = Path(self.root, "real")
        target.mkdir()
        os.chmod(target, 0o700)
        link = Path(self.root, "link")
        link.symlink_to(target)
        out = io.StringIO()
        code = runner.main(["--signal-cleanup", str(link)], stdout=out)
        self.assertEqual(code, 2)
        self.assertIn("INTENT_UNSAFE_PATH", out.getvalue())

    def test_dl57_process_sigint_runs_cleanup_once(self):
        server = self.start_server()
        plan = self.make_plan(server.core)
        config = self.write_config(server.core)
        asset = rev.asset_id("tag")
        server.state.tags.append({"name": asset})
        log = rev.IntentLog(self.root)
        log.record({"asset": asset, "resource": "tag", "name": asset, "project": "project"})
        child = textwrap.dedent("""
            import json, os, signal, sys
            sys.path.insert(0, sys.argv[1])
            import test_runner as runner
            import test_reversible as rev
            plan = runner.plan_from_config(json.loads(open(sys.argv[3], encoding="utf-8").read()))
            deleter = rev.resource_deleter(plan, runner.default_transport(plan))
            runner.install_signal_cleanup(sys.argv[2], deleter, plan=plan)
            os.kill(os.getpid(), signal.SIGINT)
            print("survived")
        """)
        proc = subprocess.run(
            [SYSTEM_PYTHON, "-I", "-B", "-c", child, str(PY_DIR), self.root, str(config)],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 128 + int(signal.SIGINT), proc.stderr)
        self.assertNotIn("survived", proc.stdout)
        self.assertEqual(server.state.tags, [])
        folded = rev.IntentLog(self.root).folded_entries()
        self.assertTrue(any(row.get("asset") == asset and row.get("done") is True for row in folded))
        second = subprocess.run(
            [SYSTEM_PYTHON, "-I", "-B", str(PY_DIR / "test_runner.py"),
             "--signal-cleanup", self.root, "--signal-name", "SIGINT",
             "--config", str(config), "--state-dir", self.root],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(second.returncode, 0, second.stderr + second.stdout)
        payload = json.loads(second.stdout)
        self.assertEqual(payload["deleted"], [])
        self.assertEqual(payload["unresolved"], [])

    def test_dl57_bash_sigint_chains_cleanup(self):
        server = self.start_server()
        config = self.write_config(server.core)
        asset = rev.asset_id("tag")
        server.state.tags.append({"name": asset})
        log = rev.IntentLog(self.root)
        log.record({"asset": asset, "resource": "tag", "name": asset, "project": "project"})
        marker = Path(self.root, "bash-marker.txt")
        script = textwrap.dedent("""
            set -euo pipefail
            cleanup_tmp() { printf 'tmp\\n' >> "$MARKER"; }
            # shellcheck source=/dev/null
            source "$OPS"
            dl_test_arm_cleanup "$INTENT"
            kill -INT $$
            printf 'survived\\n'
        """)
        env = os.environ.copy()
        env["MARKER"] = str(marker)
        env["OPS"] = str(ROOT / "scripts/deploy_local/sh_40_ops.sh")
        env["INTENT"] = self.root
        env["DL_TEST_CONFIG"] = str(config)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual(proc.returncode, 130, proc.stderr + proc.stdout)
        self.assertNotIn("survived", proc.stdout)
        text = marker.read_text(encoding="utf-8") if marker.exists() else ""
        self.assertIn("tmp", text)
        self.assertEqual(server.state.tags, [])
        self.assertIn("deleted", proc.stdout)

        armed = self.start_server()
        armed_config = self.write_config(armed.core)
        armed_asset = rev.asset_id("tag")
        armed.state.tags.append({"name": armed_asset})
        rev.IntentLog(self.root).record({
            "asset": armed_asset, "resource": "tag", "name": armed_asset, "project": "project",
        })
        arm_script = textwrap.dedent("""
            set -euo pipefail
            cleanup_tmp() { printf 'tmp\\n' >> "$MARKER"; }
            # shellcheck source=/dev/null
            source "$OPS"
            dl_test_reversible --dry-run --json --config "$CONFIG" --state-dir "$INTENT" >/dev/null
            [[ -z "$(trap -p INT)" ]]
            # Interrupt at live runner dispatch. Restore the real module for trap replay.
            dl_ops_module() {
                [[ "$1" == test_runner && "$2" == --mode=reversible-write ]]
                source "$OPS"
                kill -INT $$
            }
            dl_test_reversible --json --config "$CONFIG" --state-dir "$INTENT"
            printf 'survived\\n'
        """)
        env["CONFIG"] = str(armed_config)
        env["DL_TEST_CONFIG"] = str(armed_config)
        proc = subprocess.run(["bash", "-c", arm_script], capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual(proc.returncode, 130, proc.stderr + proc.stdout)
        self.assertNotIn("survived", proc.stdout)
        self.assertEqual(armed.state.tags, [])

    def test_dl57_cli_and_installer_are_wired(self):
        source = (ROOT / "scripts/deploy_local/sh_40_ops.sh").read_text(encoding="utf-8")
        self.assertIn("dl_test_arm_cleanup()", source)
        self.assertIn("dl_ops_cleanup_pending()", source)
        self.assertIn("dl_test_arm_cleanup \"$DL_TEST_INTENT_ROOT\"", source)
        installer = (ROOT / "deploy-local.sh").read_text(encoding="utf-8")
        self.assertIn("dl_test_arm_cleanup()", installer)
        self.assertIn("--signal-cleanup", installer)
        self.assertIn("independent_probe", installer)
        self.assertTrue(rev.CLI_ENABLED)
        stderr = io.StringIO()
        rc = app.cli_main(["test", "--mode=reversible-write"], stdout=io.StringIO(), stderr=stderr,
                          environ={}, stage=17, unlocked=())
        self.assertEqual(rc, 78)
        self.assertEqual(json.loads(stderr.getvalue())["error"]["code"], "REVERSIBLE_WRITE_NOT_YET_ENABLED")
        stdout = io.StringIO()
        rc = runner.main(["--signal-cleanup", self.root, "--signal-name", "SIGINT"], stdout=stdout)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(rc, 0, stdout.getvalue())
        self.assertEqual(payload["deleted"], [])
        self.assertEqual(payload["unresolved"], [])
        self.assertIn("report", payload)

        incomplete = runner.run_mode(self.make_plan(), "reversible-write", transport=None)
        self.assertNotEqual(incomplete["status"], "pass")
        out = io.StringIO()
        # An incomplete run must fail even when the public gate is open.
        self.assertTrue(incomplete["counts"]["fail"] or incomplete["counts"].get("manual") or incomplete["status"] != "pass")
        self.assertEqual(out.getvalue(), "")

    def test_dl57_zero_skip_guard(self):
        tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
        empty = []
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, ast.FunctionDef) and item.name.startswith("test_"):
                        if not any(isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute) and child.func.attr.startswith("assert") for child in ast.walk(item)):
                            empty.append(item.name)
        self.assertEqual(empty, [])
        self.assertGreaterEqual(len([name for name in dir(self) if name.startswith("test_")]), 12)




def _common(data):
    return {"req_result": True, "data": data, "err_message": ""}


class Mega2Fixture:
    """Route-strict double. Listings include a foreign key before the created key."""

    def __init__(self):
        self.calls = []
        self.ssh = {3: {"id": 3, "title": "foreign", "finger": "SHA256:foreign"}}
        self.gpg = {"FOREIGNKEYID0001": {"key_id": "FOREIGNKEYID0001", "fingerprint": "FOREIGN"}}
        self.tags = {}
        self.tokens = []
        self.hooks = {}
        self.next_ssh = 17
        self.next_hook = 11
        self.uploads = {}

    def handle(self, method, path, body):
        route = path.split("?", 1)[0]
        self.calls.append((method, route, body))
        if method == "POST" and route == "/api/v1/user/ssh":
            finger = rev.openssh_sha256_fingerprint(body["ssh_key"])
            key_id = self.next_ssh
            self.next_ssh += 1
            self.ssh[key_id] = {"id": key_id, "title": body["title"], "ssh_key": body["ssh_key"], "finger": finger}
            return 200, _common(None)
        if method == "GET" and route == "/api/v1/user/ssh/list":
            return 200, _common(list(self.ssh.values()))
        if method == "DELETE" and route.startswith("/api/v1/user/ssh/"):
            key_id = int(route.rsplit("/", 1)[-1])
            if key_id not in self.ssh:
                return 404, {"error": "missing"}
            del self.ssh[key_id]
            return 200, _common(None)
        if method == "POST" and route == "/api/v1/gpg/add":
            fingerprint, key_id = rev.gpg_ids_from_armored(body["gpg_content"])
            self.gpg[key_id] = {"key_id": key_id, "fingerprint": fingerprint, "public_key": body["gpg_content"]}
            return 200, _common(None)
        if method == "GET" and route == "/api/v1/gpg/list":
            return 200, _common(list(self.gpg.values()))
        if method == "DELETE" and route == "/api/v1/gpg/remove":
            key_id = (body or {}).get("key_id")
            if key_id not in self.gpg or key_id == "FOREIGNKEYID0001":
                return 404, {"error": "missing"}
            del self.gpg[key_id]
            return 200, _common(None)
        if method == "POST" and route == "/api/v1/tags":
            self.tags[body["name"]] = {"name": body["name"]}
            return 200, _common({"name": body["name"]})
        if method == "GET" and route == "/api/v1/tags/list":
            return 200, _common({"total": len(self.tags), "items": list(self.tags.values())})
        if method == "DELETE" and route.startswith("/api/v1/tags/"):
            self.tags.pop(route.rsplit("/", 1)[-1], None)
            return 200, _common(None)
        if method == "POST" and route == "/api/v1/user/token/generate":
            self.tokens.append({"id": 4242, "token": "dltest-token-value"})
            return 200, _common("dltest-token-value")
        if method == "GET" and route == "/api/v1/user/token/list":
            return 200, _common(list(self.tokens))
        if method == "DELETE" and route == "/api/v1/user/token/4242":
            self.tokens = []
            return 200, _common(None)
        if method == "POST" and route == "/api/v1/webhooks":
            self.hooks[11] = {"id": 11}
            return 200, _common({"id": 11})
        if method == "GET" and route.startswith("/api/v1/webhooks"):
            return 200, _common({"total": len(self.hooks), "items": list(self.hooks.values())})
        if method == "DELETE" and route.startswith("/api/v1/webhooks/"):
            self.hooks.pop(int(route.rsplit("/", 1)[-1]), None)
            return 200, _common(None)
        if method == "POST" and route == "/v2/project/blobs/uploads/":
            self.uploads["u"] = True
            return 202, None
        if method == "DELETE" and route.startswith("/v2/project/blobs/uploads/"):
            self.uploads.clear()
            return 204, None
        return 404, {"error": "unmatched"}

    def transport(self, method, url, headers, body):
        path = url.split("://", 1)[-1]
        path = path[path.find("/"):] if "/" in path else url
        decoded = None if body in (None, b"", "") else json.loads(body.decode("utf-8") if isinstance(body, (bytes, bytearray)) else body)
        status, payload = self.handle(method, path, decoded)
        headers_out = {}
        if status == 202:
            headers_out = {"Docker-Upload-UUID": "dltest-upload-uuid"}
            payload = None
        return {"status": status, "headers": headers_out, "body": payload}


class Dl128Tests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="dltest-dl128-")
        os.chmod(self.root, 0o700)
        self.fixture = Mega2Fixture()
        rev._RUN_KEYS.clear()

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)
        rev._RUN_KEYS.clear()
        rev.KEEP_TEST_DATA = False
        rev.ADAPTER_RUN = False

    def plan(self, features=None):
        return runner.plan_from_config({
            "mode": "megaui",
            "features": features or {"oci": True, "ssh": True, "gpg": True, "tokens": True},
            "targets": {"core": "http://127.0.0.1:9", "intent_root": self.root},
            "project": "project",
            "auth": {"token": "dltest-auth-token", "user_id": "dltest-user", "cookie": SESSION_COOKIE, "admin": True},
        })

    def test_dl128_public_cli_opens_and_adapter_executes(self):
        self.assertTrue(rev.CLI_ENABLED)
        self.assertTrue(rev.PUBLIC_CLI_OPEN)
        stderr = io.StringIO()
        rc = app.cli_main(["test", "--mode=reversible-write"], stdout=io.StringIO(), stderr=stderr,
                          environ={}, stage=17, unlocked=())
        self.assertEqual(rc, 78)
        self.assertEqual(json.loads(stderr.getvalue())["error"]["code"], "REVERSIBLE_WRITE_NOT_YET_ENABLED")
        out = io.StringIO()
        code = runner.main(["--mode=reversible-write", "--json"],
                           stdin=io.StringIO(json.dumps({"mode": "megaui"})), stdout=out, environ={})
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out.getvalue())["error"]["code"], "INTENT_ROOT_REQUIRED")
        summary = runner.run_mode(self.plan(), "reversible-write", transport=self.fixture.transport)
        rows = {row["case"]: row for row in summary["cases"]}
        self.assertIn(rows["reversible.ssh_key"]["status"], ("pass", "manual"))
        self.assertIn(rows["reversible.gpg_key"]["status"], ("pass", "manual"))
        self.assertNotIn("reversible.signal_cleanup", rows)
        source = (ROOT / "scripts/deploy_local/sh_40_ops.sh").read_text(encoding="utf-8")
        self.assertIn("DL_REVERSIBLE_ADAPTER=1", source)
        adapter = subprocess.run(
            ["bash", "-c", 'source "$1"; dl_test_reversible --dry-run --json', "dl128",
             str(ROOT / "scripts/deploy_local/sh_40_ops.sh")],
            capture_output=True, text=True, timeout=30, cwd=str(ROOT),
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        )
        self.assertEqual(adapter.returncode, 0, adapter.stderr)
        self.assertEqual(json.loads(adapter.stdout)["mode"], "reversible-write")

    def test_dl128_ssh_delete_uses_fingerprint_among_several_keys(self):
        outcome = rev._case_ssh_key(self.plan(), self.fixture.transport)
        deletes = [call for call in self.fixture.calls if call[0] == "DELETE"]
        self.assertEqual(len(deletes), 1)
        self.assertEqual(deletes[0][1], "/api/v1/user/ssh/17")
        self.assertIn(3, self.fixture.ssh)
        self.assertNotIn(17, self.fixture.ssh)
        self.assertTrue(outcome["fingerprint"].startswith("SHA256:"))
        self.assertNotEqual(outcome["id"], 3)

    def test_dl128_gpg_delete_uses_key_id_among_several_keys(self):
        outcome = rev._case_gpg_key(self.plan(), self.fixture.transport)
        deletes = [call for call in self.fixture.calls if call[0] == "DELETE" and call[1] == "/api/v1/gpg/remove"]
        self.assertEqual(deletes[0][2], {"key_id": outcome["key_id"]})
        self.assertIn("FOREIGNKEYID0001", self.fixture.gpg)
        self.assertNotIn(outcome["key_id"], self.fixture.gpg)
        entries = rev.IntentLog(self.root).entries()
        self.assertTrue(any(entry.get("key_id") == outcome["key_id"] for entry in entries))

    def test_dl128_keep_test_data_retains_ssh_and_gpg(self):
        summary = runner.run_mode(self.plan(), "reversible-write", transport=self.fixture.transport, keep_test_data=True)
        self.assertFalse(summary["residue"]["zero_residue_claim"])
        self.assertEqual(summary["residue"]["state"], rev.KEEP_TEST_DATA_STATE)
        self.assertNotEqual(summary["status"], "pass")
        self.assertEqual([call for call in self.fixture.calls if call[0] == "DELETE"], [])
        pending = rev.SignalCleanup(rev.IntentLog(self.root), None).pending()
        self.assertTrue(any(entry.get("kept") is True for entry in rev.IntentLog(self.root).entries()))
        self.assertTrue(pending)
        in_run = rev.SignalCleanup(rev.IntentLog(self.root), lambda entry: None, include_kept=False).pending()
        self.assertEqual(in_run, [])

    def test_dl128_cleanup_reresolves_ssh_and_rejects_preview_cleanup(self):
        log = rev.IntentLog(self.root)
        public, fingerprint = rev.generate_ssh_material()
        self.fixture.handle("POST", "/api/v1/user/ssh", {"title": "dltest-ssh-key-x", "ssh_key": public})
        log.record({"asset": "dltest-ssh-key-x", "resource": "ssh_key", "fingerprint": fingerprint})
        log.record({"asset": "dltest-tag-later", "resource": "tag", "name": "dltest-tag-later"})
        self.fixture.tags["dltest-tag-later"] = {"name": "dltest-tag-later"}
        report = rev.SignalCleanup(log, rev.resource_deleter(self.plan(), self.fixture.transport)).cleanup("SIGINT")
        self.assertEqual(sorted(report["removed"]), ["dltest-ssh-key-x", "dltest-tag-later"])
        self.assertNotIn(17, self.fixture.ssh)
        out = io.StringIO()
        code = runner.main(["--signal-cleanup", self.root, "--dry-run"], stdout=out)
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out.getvalue())["error"]["code"], "CONFLICTING_ARGUMENT")

    def test_dl128_context_omits_token_and_reader_needs_expected_identity(self):
        plan = self.plan()
        plan["run_id"] = "dltest-run"
        runner.write_run_context(self.root, plan)
        text = Path(self.root, "run-context.json").read_text(encoding="utf-8")
        self.assertNotIn("dltest-auth-token", text)
        self.assertNotIn('"token"', text)
        reader = rev.RowReader("mega2", "instance-a", 0)
        before = rev._prove_before_delete(self.plan(), {"reader": reader, "http": self.fixture.transport},
                                          "gpg_key", {"user_id": "dltest-user", "key_id": "k"})
        self.assertEqual(before["state"], rev.UNVERIFIED_MANUAL_CHECK)
        self.assertEqual(before["reason"], "missing-expected-identity")

    def test_dl128_adapter_main_executes_and_keep_flag_reaches_runner(self):
        config = Path(self.root, "plan.json")
        config.write_text(json.dumps({
            "mode": "megaui",
            "features": {"oci": True, "ssh": True, "gpg": True, "tokens": True},
            "targets": {"core": "http://127.0.0.1:9", "intent_root": self.root},
            "project": "project",
            "auth": {"token": "dltest-auth-token", "user_id": "dltest-user", "cookie": SESSION_COOKIE, "admin": True},
        }), encoding="utf-8")
        out = io.StringIO()
        code = runner.main(
            ["--mode=reversible-write", "--json", "--config", str(config)],
            stdout=out, environ={"DL_REVERSIBLE_ADAPTER": "1"},
            transport_factory=lambda plan: self.fixture.transport,
        )
        summary = json.loads(out.getvalue())
        self.assertEqual(code, 1)
        self.assertNotEqual(summary["status"], "pass")
        rows = {row["case"]: row for row in summary["cases"]}
        self.assertEqual(rows["reversible.cli_gate"]["status"], "pass")
        self.assertIn(rows["reversible.ssh_key"]["status"], ("pass", "manual"))
        self.assertTrue(Path(self.root, "run-context.json").is_file())
        self.assertNotIn("dltest-auth-token", Path(self.root, "run-context.json").read_text(encoding="utf-8"))
        kept_root = tempfile.mkdtemp(prefix="dltest-keep-")
        os.chmod(kept_root, 0o700)
        try:
            kept_config = Path(kept_root, "plan.json")
            document = json.loads(config.read_text(encoding="utf-8"))
            document["targets"]["intent_root"] = kept_root
            kept_config.write_text(json.dumps(document), encoding="utf-8")
            kept_fixture = Mega2Fixture()
            kept_out = io.StringIO()
            kept_code = runner.main(
                ["--mode=reversible-write", "--json", "--keep-test-data", "--config", str(kept_config)],
                stdout=kept_out, environ={"DL_REVERSIBLE_ADAPTER": "1"},
                transport_factory=lambda plan: kept_fixture.transport,
            )
            kept = json.loads(kept_out.getvalue())
            self.assertEqual(kept_code, 1)
            self.assertEqual(kept["status"], "incomplete")
            self.assertFalse(kept["residue"]["zero_residue_claim"])
            self.assertEqual([call for call in kept_fixture.calls if call[0] == "DELETE"], [])
            self.assertTrue(kept_fixture.ssh.get(17))
            self.assertTrue(any(key != "FOREIGNKEYID0001" for key in kept_fixture.gpg))
        finally:
            shutil.rmtree(kept_root, ignore_errors=True)

    def test_dl128_failed_listing_cannot_verify_absence(self):
        calls = {"n": 0}

        def http(method, path, body):
            if method == "POST" and path == "/api/v1/tags":
                return {"status": 200, "body": _common({"name": body["name"]})}
            if method == "DELETE" and path.startswith("/api/v1/tags/"):
                return {"status": 200, "body": _common(None)}
            if method == "GET" and path.startswith("/api/v1/tags/list"):
                calls["n"] += 1
                if calls["n"] == 1:
                    return {"status": 503, "body": {"req_result": False, "data": []}}
                return {"status": 200, "body": _common({"total": 0, "items": []})}
            return {"status": 404, "body": {}}

        plan = self.plan()
        outcome = rev._case_tag_delete(plan, {"http": http, "verify_listing": True, "intent_root": self.root})
        self.assertNotEqual(outcome["state"], rev.VERIFIED_ABSENT)
        self.assertEqual(outcome["state"], rev.UNVERIFIED_MANUAL_CHECK)

    def test_dl128_zero_skip_guard(self):
        tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
        empty = []
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, ast.FunctionDef) and item.name.startswith("test_"):
                        if not any(isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)
                                   and child.func.attr.startswith("assert") for child in ast.walk(item)):
                            empty.append(item.name)
        self.assertEqual(empty, [])
        names = [name for name in dir(self) if name.startswith("test_dl128_")]
        self.assertGreaterEqual(len(names), 6)



    def test_dl128_public_cli_opens_and_adapter_executes(self):
        self.assertTrue(rev.CLI_ENABLED)
        self.assertTrue(rev.PUBLIC_CLI_OPEN)
        stderr = io.StringIO()
        rc = app.cli_main(["test", "--mode=reversible-write"], stdout=io.StringIO(), stderr=stderr,
                          environ={}, stage=17, unlocked=())
        self.assertEqual(rc, 78)
        self.assertEqual(json.loads(stderr.getvalue())["error"]["code"], "REVERSIBLE_WRITE_NOT_YET_ENABLED")
        out = io.StringIO()
        code = runner.main(["--mode=reversible-write", "--json"],
                           stdin=io.StringIO(json.dumps({"mode": "megaui"})), stdout=out, environ={})
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out.getvalue())["error"]["code"], "INTENT_ROOT_REQUIRED")
        summary = runner.run_mode(self.plan(), "reversible-write", transport=self.fixture.transport)
        rows = {row["case"]: row for row in summary["cases"]}
        self.assertIn(rows["reversible.ssh_key"]["status"], ("pass", "manual"))
        self.assertIn(rows["reversible.gpg_key"]["status"], ("pass", "manual"))
        self.assertNotIn("reversible.signal_cleanup", rows)
        source = (ROOT / "scripts/deploy_local/sh_40_ops.sh").read_text(encoding="utf-8")
        self.assertIn("DL_REVERSIBLE_ADAPTER=1", source)
        adapter = subprocess.run(
            ["bash", "-c", 'source "$1"; dl_test_reversible --dry-run --json', "dl128",
             str(ROOT / "scripts/deploy_local/sh_40_ops.sh")],
            capture_output=True, text=True, timeout=30, cwd=str(ROOT),
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        )
        self.assertEqual(adapter.returncode, 0, adapter.stderr)
        self.assertEqual(json.loads(adapter.stdout)["mode"], "reversible-write")

    def test_dl128_ssh_delete_uses_fingerprint_among_several_keys(self):
        outcome = rev._case_ssh_key(self.plan(), self.fixture.transport)
        deletes = [call for call in self.fixture.calls if call[0] == "DELETE"]
        self.assertEqual(len(deletes), 1)
        self.assertEqual(deletes[0][1], "/api/v1/user/ssh/17")
        self.assertIn(3, self.fixture.ssh)
        self.assertNotIn(17, self.fixture.ssh)
        self.assertTrue(outcome["fingerprint"].startswith("SHA256:"))
        self.assertNotEqual(outcome["id"], 3)

    def test_dl128_gpg_delete_uses_key_id_among_several_keys(self):
        outcome = rev._case_gpg_key(self.plan(), self.fixture.transport)
        deletes = [call for call in self.fixture.calls if call[0] == "DELETE" and call[1] == "/api/v1/gpg/remove"]
        self.assertEqual(deletes[0][2], {"key_id": outcome["key_id"]})
        self.assertIn("FOREIGNKEYID0001", self.fixture.gpg)
        self.assertNotIn(outcome["key_id"], self.fixture.gpg)
        entries = rev.IntentLog(self.root).entries()
        self.assertTrue(any(entry.get("key_id") == outcome["key_id"] for entry in entries))

    def test_dl128_keep_test_data_retains_ssh_and_gpg(self):
        summary = runner.run_mode(self.plan(), "reversible-write", transport=self.fixture.transport, keep_test_data=True)
        self.assertFalse(summary["residue"]["zero_residue_claim"])
        self.assertEqual(summary["residue"]["state"], rev.KEEP_TEST_DATA_STATE)
        self.assertNotEqual(summary["status"], "pass")
        self.assertEqual([call for call in self.fixture.calls if call[0] == "DELETE"], [])
        pending = rev.SignalCleanup(rev.IntentLog(self.root), None).pending()
        self.assertTrue(any(entry.get("kept") is True for entry in rev.IntentLog(self.root).entries()))
        self.assertTrue(pending)
        in_run = rev.SignalCleanup(rev.IntentLog(self.root), lambda entry: None, include_kept=False).pending()
        self.assertEqual(in_run, [])

    def test_dl128_cleanup_reresolves_ssh_and_rejects_preview_cleanup(self):
        log = rev.IntentLog(self.root)
        public, fingerprint = rev.generate_ssh_material()
        self.fixture.handle("POST", "/api/v1/user/ssh", {"title": "dltest-ssh-key-x", "ssh_key": public})
        log.record({"asset": "dltest-ssh-key-x", "resource": "ssh_key", "fingerprint": fingerprint})
        log.record({"asset": "dltest-tag-later", "resource": "tag", "name": "dltest-tag-later"})
        self.fixture.tags["dltest-tag-later"] = {"name": "dltest-tag-later"}
        report = rev.SignalCleanup(log, rev.resource_deleter(self.plan(), self.fixture.transport)).cleanup("SIGINT")
        self.assertEqual(sorted(report["removed"]), ["dltest-ssh-key-x", "dltest-tag-later"])
        self.assertNotIn(17, self.fixture.ssh)
        out = io.StringIO()
        code = runner.main(["--signal-cleanup", self.root, "--dry-run"], stdout=out)
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out.getvalue())["error"]["code"], "CONFLICTING_ARGUMENT")

    def test_dl128_context_omits_token_and_reader_needs_expected_identity(self):
        plan = self.plan()
        plan["run_id"] = "dltest-run"
        runner.write_run_context(self.root, plan)
        text = Path(self.root, "run-context.json").read_text(encoding="utf-8")
        self.assertNotIn("dltest-auth-token", text)
        self.assertNotIn('"token"', text)
        reader = rev.RowReader("mega2", "instance-a", 0)
        before = rev._prove_before_delete(self.plan(), {"reader": reader, "http": self.fixture.transport},
                                          "gpg_key", {"user_id": "dltest-user", "key_id": "k"})
        self.assertEqual(before["state"], rev.UNVERIFIED_MANUAL_CHECK)
        self.assertEqual(before["reason"], "missing-expected-identity")

    def test_dl128_adapter_main_executes_and_keep_flag_reaches_runner(self):
        config = Path(self.root, "plan.json")
        config.write_text(json.dumps({
            "mode": "megaui",
            "features": {"oci": True, "ssh": True, "gpg": True, "tokens": True},
            "targets": {"core": "http://127.0.0.1:9", "intent_root": self.root},
            "project": "project",
            "auth": {"token": "dltest-auth-token", "user_id": "dltest-user", "cookie": SESSION_COOKIE, "admin": True},
        }), encoding="utf-8")
        out = io.StringIO()
        code = runner.main(
            ["--mode=reversible-write", "--json", "--config", str(config)],
            stdout=out, environ={"DL_REVERSIBLE_ADAPTER": "1"},
            transport_factory=lambda plan: self.fixture.transport,
        )
        summary = json.loads(out.getvalue())
        self.assertEqual(code, 1)
        self.assertNotEqual(summary["status"], "pass")
        rows = {row["case"]: row for row in summary["cases"]}
        self.assertEqual(rows["reversible.cli_gate"]["status"], "pass")
        self.assertIn(rows["reversible.ssh_key"]["status"], ("pass", "manual"))
        self.assertTrue(Path(self.root, "run-context.json").is_file())
        self.assertNotIn("dltest-auth-token", Path(self.root, "run-context.json").read_text(encoding="utf-8"))
        kept_root = tempfile.mkdtemp(prefix="dltest-keep-")
        os.chmod(kept_root, 0o700)
        try:
            kept_config = Path(kept_root, "plan.json")
            document = json.loads(config.read_text(encoding="utf-8"))
            document["targets"]["intent_root"] = kept_root
            kept_config.write_text(json.dumps(document), encoding="utf-8")
            kept_fixture = Mega2Fixture()
            kept_out = io.StringIO()
            kept_code = runner.main(
                ["--mode=reversible-write", "--json", "--keep-test-data", "--config", str(kept_config)],
                stdout=kept_out, environ={"DL_REVERSIBLE_ADAPTER": "1"},
                transport_factory=lambda plan: kept_fixture.transport,
            )
            kept = json.loads(kept_out.getvalue())
            self.assertEqual(kept_code, 1)
            self.assertEqual(kept["status"], "incomplete")
            self.assertFalse(kept["residue"]["zero_residue_claim"])
            self.assertEqual([call for call in kept_fixture.calls if call[0] == "DELETE"], [])
            self.assertTrue(kept_fixture.ssh.get(17))
            self.assertTrue(any(key != "FOREIGNKEYID0001" for key in kept_fixture.gpg))
        finally:
            shutil.rmtree(kept_root, ignore_errors=True)

    def test_dl128_failed_listing_cannot_verify_absence(self):
        calls = {"n": 0}

        def http(method, path, body):
            if method == "POST" and path == "/api/v1/tags":
                return {"status": 200, "body": _common({"name": body["name"]})}
            if method == "DELETE" and path.startswith("/api/v1/tags/"):
                return {"status": 200, "body": _common(None)}
            if method == "GET" and path.startswith("/api/v1/tags/list"):
                calls["n"] += 1
                if calls["n"] == 1:
                    return {"status": 503, "body": {"req_result": False, "data": []}}
                return {"status": 200, "body": _common({"total": 0, "items": []})}
            return {"status": 404, "body": {}}

        plan = self.plan()
        outcome = rev._case_tag_delete(plan, {"http": http, "verify_listing": True, "intent_root": self.root})
        self.assertNotEqual(outcome["state"], rev.VERIFIED_ABSENT)
        self.assertEqual(outcome["state"], rev.UNVERIFIED_MANUAL_CHECK)

    def test_dl128_zero_skip_guard(self):
        tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
        empty = []
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, ast.FunctionDef) and item.name.startswith("test_"):
                        if not any(isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)
                                   and child.func.attr.startswith("assert") for child in ast.walk(item)):
                            empty.append(item.name)
        self.assertEqual(empty, [])
        names = [name for name in dir(self) if name.startswith("test_dl128_")]
        self.assertGreaterEqual(len(names), 6)

if __name__ == "__main__":
    unittest.main()
