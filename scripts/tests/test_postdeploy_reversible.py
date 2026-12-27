import ast
import io
import json
import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path
import sys
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy_local/py"))
import test_reversible as rev
import test_runner as runner
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import app

UUID_TOKEN = "550e8400-e29b-41d4-a716-446655440000"
UUID_MASK = "550e840-******-0000"
SESSION_COOKIE = "mega_session=dltest-session"


def common(data):
    return {"req_result": True, "data": data, "err_message": ""}


def listed_mask(token):
    text = str(token)
    if text.isascii() and len(text) >= 32:
        return text[:7] + "-******-" + text[32:]
    return "******"


class Recorder:
    """HTTP double that mirrors the Mega2 router paths and envelopes."""

    def __init__(self, token=UUID_TOKEN):
        self.calls = []
        self.token = token
        self.tokens = []
        self.tags = {}
        self.webhooks = {}
        self.next_webhook = 11

    def __call__(self, method, path, body):
        self.calls.append((method, path, body))
        if method == "POST" and path == "/api/v1/user/token/generate":
            if not isinstance(body, dict) or "expires_in_days" not in body:
                return {"status": 400, "body": common(None)}
            self.tokens.append({"id": 4242, "token": listed_mask(self.token)})
            return {"status": 200, "body": common(self.token),
                    "headers": {"Location": "/api/v1/user/token/4242"}}
        if method == "GET" and path == "/api/v1/user/token/list":
            return {"status": 200, "body": common(list(self.tokens))}
        if method == "DELETE" and path == "/api/v1/user/token/4242":
            return {"status": 200, "body": common(None)}
        if method == "POST" and path == "/api/v1/tags":
            name = (body or {}).get("name")
            self.tags[name] = {"name": name}
            return {"status": 200, "body": common({"name": name})}
        if method == "DELETE" and path.startswith("/api/v1/tags/") and path.count("/") == 4:
            return {"status": 200, "body": common({"name": path.rsplit("/", 1)[-1]})}
        if method == "POST" and path == "/api/v1/webhooks":
            required = ("target_url", "secret", "event_types", "active")
            if not isinstance(body, dict) or any(key not in body for key in required) or "name" in body:
                return {"status": 400, "body": common(None)}
            webhook_id = self.next_webhook
            self.webhooks[webhook_id] = body
            return {"status": 200, "body": common({"id": webhook_id, "target_url": body["target_url"], "active": body["active"]})}
        if method == "DELETE" and path == "/api/v1/webhooks/11":
            return {"status": 200, "body": common(None)}
        if method == "POST" and path == "/v2/project/blobs/uploads/":
            return {
                "status": 202,
                "headers": {
                    "Docker-Upload-UUID": "dltest-upload-uuid",
                    "Location": "/v2/project/blobs/uploads/dltest-upload-uuid",
                },
                "body": None,
            }
        if method == "DELETE" and path == "/v2/project/blobs/uploads/dltest-upload-uuid":
            return {"status": 204, "body": None}
        return {"status": 404, "body": {"error": "unmatched " + method + " " + path}}


class CookieGuard:
    """Four-argument double that returns 401 on LoginUser routes without Cookie."""

    def __init__(self, inner=None):
        self.inner = inner or Recorder()
        self.calls = []

    def __call__(self, method, url, headers, body):
        path = url.split("://", 1)[-1]
        slash = path.find("/")
        path = path[slash:] if slash >= 0 else path
        decoded = None
        if isinstance(body, (bytes, bytearray)) and body:
            decoded = json.loads(body.decode("utf-8"))
        elif body not in (None, b"", ""):
            decoded = body
        self.calls.append((method, path, dict(headers), decoded))
        if path.startswith("/api/v1/user/token") and not (headers or {}).get("Cookie"):
            return {"status": 401, "body": {"error": "session required"}}
        return self.inner(method, path, decoded)


def make_plan(**overrides):
    document = {
        "mode": "megaui",
        "access": "local",
        "features": {"traces": False, "oci": True, "ssh": False, "gpg": False, "tokens": True},
        "targets": {"core": "http://127.0.0.1:9000"},
        "project": "project",
        "auth": {"token": "dltest-auth-token", "cookie": SESSION_COOKIE, "admin": True},
    }
    document.update(overrides)
    return runner.plan_from_config(document)


class ReversibleWriteTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="dltest-case-")
        os.chmod(self.root, 0o700)
        rev.clear_secrets()

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)
        rev.clear_secrets()

    def plan(self, **overrides):
        targets = {"core": "http://127.0.0.1:9000", "intent_root": self.root}
        targets.update(overrides.pop("targets", {}))
        auth = overrides.pop("auth", {"token": "dltest-auth-token", "cookie": SESSION_COOKIE, "admin": True})
        return make_plan(targets=targets, auth=auth, **overrides)

    def test_dl17_whitelist_allows_only_six_classes(self):
        self.assertEqual(rev.RESOURCE_CLASSES, ("tag", "access_token", "ssh_key", "gpg_key", "webhook", "oci_upload"))
        self.assertEqual(set(rev.CONTRACTS), set(rev.RESOURCE_CLASSES))
        self.assertTrue(rev.whitelisted("tag"))
        for resource in ("git_push", "change_list", "oci_manifest", "artifact", "trace", "project"):
            self.assertFalse(rev.whitelisted(resource))
        self.assertEqual(rev._case_whitelist(self.plan(), Recorder()), {"classes": 6})
        self.assertEqual(rev.CONTRACTS["tag"].create_path, "/api/v1/tags")
        self.assertEqual(rev.CONTRACTS["tag"].delete_path, "/api/v1/tags/{name}")
        self.assertEqual(rev.DELETE_STATUS["tag"], 200)
        self.assertEqual(rev.DELETE_STATUS["access_token"], 200)
        self.assertEqual(rev.DELETE_STATUS["ssh_key"], 200)
        self.assertEqual(rev.DELETE_STATUS["gpg_key"], 200)
        self.assertEqual(rev.DELETE_STATUS["oci_upload"], 204)
        self.assertEqual(rev.CONTRACTS["gpg_key"].delete_path, "/api/v1/gpg/remove")
        log = rev.IntentLog(self.root)
        writer = rev.ReversibleWriter(Recorder(), log)
        before = []
        with self.assertRaises(rev.ModeGateError) as raised:
            writer.create("/api/v1/webhooks", {"name": "x"}, {"asset": "dltest-wrong-path", "resource": "tag"})
        self.assertEqual(raised.exception.code, "WRITE_NOT_WHITELISTED")
        self.assertEqual(writer.calls, before)

    def test_dl17_shape_matrix_skips_uncovered_resources(self):
        summary = runner.run_mode(self.plan(features={"oci": False, "ssh": False, "gpg": False}),
                                  "reversible-write", transport=Recorder())
        rows = {row["case"]: row for row in summary["cases"]}
        self.assertEqual(rows["reversible.oci_upload"]["status"], "skip")
        self.assertEqual(rows["reversible.oci_upload"]["reason"], "oci-disabled")
        self.assertEqual(rows["reversible.ssh_key"]["status"], "skip")
        self.assertEqual(rows["reversible.gpg_key"]["status"], "skip")
        self.assertEqual(rows["reversible.shape_matrix"]["status"], "pass")
        self.assertEqual(summary["counts"]["fail"], 0)
        report = runner.run_mode(self.plan(features={"oci": False}), "reversible-write", dry_run=True)
        decisions = {row["case"]: row for row in report["cases"]}
        self.assertEqual(decisions["reversible.tag_delete"]["decision"], "run")
        self.assertEqual(decisions["reversible.oci_upload"]["reason"], "oci-disabled")
        storage = runner.matrix(runner.plan_from_config({
            "mode": "storage-only", "features": {"oci": False}, "auth": {},
        }), "reversible-write")
        stored = {row["case"]: row for row in storage["cases"]}
        self.assertEqual(stored["reversible.webhook"]["decision"], "SKIP")
        self.assertEqual(stored["reversible.webhook"]["reason"], "storage-only-no-webhook")
        self.assertEqual(stored["reversible.access_token"]["decision"], "SKIP")
        self.assertEqual(stored["reversible.access_token"]["reason"], "storage-only-no-user-tokens")
        self.assertEqual(stored["reversible.ssh_key"]["reason"], "ssh-disabled")
        self.assertEqual(stored["reversible.gpg_key"]["reason"], "gpg-disabled")
        bare = rev.shape_matrix(self.plan(auth={}))
        self.assertEqual(bare["tag"], "auth-required")
        self.assertEqual(bare["webhook"], "auth-required")
        self.assertEqual(bare["oci_upload"], "auth-required")
        self.assertEqual(bare["access_token"], "session-required")
        cookie_only = rev.shape_matrix(self.plan(auth={"cookie": SESSION_COOKIE}))
        self.assertEqual(cookie_only["access_token"], "")
        self.assertEqual(cookie_only["tag"], "auth-required")
        bearer_only = rev.shape_matrix(self.plan(auth={"token": "dltest-auth-token"}))
        self.assertEqual(bearer_only["access_token"], "session-required")
        self.assertEqual(bearer_only["tag"], "")
        self.assertEqual(bearer_only["webhook"], "admin-required")
        admin_bearer = rev.shape_matrix(self.plan(auth={"token": "dltest-auth-token", "admin": True}))
        self.assertEqual(admin_bearer["webhook"], "")
        non_admin = rev.shape_matrix(self.plan(auth={"token": "dltest-auth-token", "admin": False}))
        self.assertEqual(non_admin["webhook"], "admin-required")
        storage_run = rev.shape_matrix({
            "mode": "storage-only",
            "features": {"oci": True},
            "auth": {"token": "dltest-auth-token"},
        })
        self.assertEqual(storage_run["tag"], "")
        self.assertEqual(storage_run["oci_upload"], "")
        self.assertEqual(storage_run["webhook"], "storage-only-no-webhook")
        oci_first = rev.shape_matrix({
            "mode": "megaui",
            "features": {"oci": False},
            "auth": {},
        })
        self.assertEqual(oci_first["oci_upload"], "oci-disabled")
        self.assertEqual(oci_first["tag"], "auth-required")
        enabled = rev.shape_matrix({
            "mode": "megaui",
            "features": {"oci": True, "ssh": True, "gpg": True},
            "auth": {"token": "dltest-auth-token", "cookie": SESSION_COOKIE, "admin": True},
        })
        self.assertEqual(enabled["ssh_key"], "")
        self.assertEqual(enabled["gpg_key"], "")
        mounted = rev.shape_matrix({
            "mode": "storage-only",
            "features": {"oci": True, "tokens": True, "ssh": True, "gpg": True},
            "auth": {
                "cookie": SESSION_COOKIE,
                "accept_user_tokens": True,
                "website_api_base_url": "http://127.0.0.1:3000",
            },
        })
        self.assertEqual(mounted["access_token"], "")
        self.assertEqual(mounted["ssh_key"], "storage-only-no-ssh")
        self.assertEqual(mounted["gpg_key"], "storage-only-no-gpg")
        disabled_tokens = rev.shape_matrix({
            "mode": "storage-only",
            "features": {"oci": True, "tokens": False},
            "auth": {
                "token": "dltest-auth-token",
                "cookie": SESSION_COOKIE,
                "accept_user_tokens": "false",
                "website_api_base_url": "http://127.0.0.1:3000",
            },
        })
        self.assertEqual(disabled_tokens["access_token"], "storage-only-no-user-tokens")
        nonstring = rev.shape_matrix({
            "mode": "megaui",
            "features": {"oci": True},
            "auth": {"authorization": ["Bearer", "dltest-auth-token"]},
        })
        self.assertEqual(nonstring["tag"], "auth-required")
        self.assertEqual(rev.auth_headers({"auth": {"authorization": ["Bearer", "x"]}}, path="/api/v1/tags"), {})

    def test_dl17_webhook_payload_active_false_without_name(self):
        payload = rev.webhook_payload("https://hooks.example.test/dltest")
        self.assertNotIn("name", payload)
        self.assertIs(payload["active"], False)
        self.assertEqual(payload["target_url"], "https://hooks.example.test/dltest")
        self.assertEqual(payload["event_types"], ["cl.created"])
        self.assertTrue(payload["secret"])
        recorder = Recorder()
        outcome = rev._case_webhook(self.plan(), recorder)
        self.assertEqual(outcome["fields"], ["active", "event_types", "secret", "target_url"])
        create = [call for call in recorder.calls if call[0] == "POST"]
        self.assertEqual(len(create), 1)
        self.assertEqual(create[0][1], "/api/v1/webhooks")
        self.assertNotIn("name", create[0][2])
        self.assertIs(create[0][2]["active"], False)
        self.assertEqual(create[0][2]["event_types"], ["cl.created"])
        deletes = [call for call in recorder.calls if call[0] == "DELETE"]
        self.assertEqual(len(deletes), 1)
        self.assertEqual(deletes[0][1], "/api/v1/webhooks/11")
        self.assertEqual(outcome["status"], 200)

    def test_dl17_stale_mask_never_authorizes_delete(self):
        other = UUID_TOKEN[:7] + "x" * 25 + UUID_TOKEN[32:]
        self.assertEqual(listed_mask(other), UUID_MASK)
        for location in (None, "/api/v1/user/token/4242"):
            class Delayed(Recorder):
                def __call__(self, method, path, body):
                    response = super().__call__(method, path, body)
                    if method == "POST":
                        self.tokens = [{"id": 9, "token": listed_mask(other)}]
                        if not location:
                            response.pop("headers")
                    return response

            delayed = Delayed()
            with self.assertRaises(AssertionError):
                rev._case_access_token(self.plan(), delayed)
            self.assertEqual([call[0] for call in delayed.calls], ["POST", "GET"])

    def test_dl17_access_token_resolves_numeric_id_before_delete(self):
        recorder = Recorder()
        outcome = rev._case_access_token(self.plan(), recorder)
        self.assertEqual(outcome["id"], 4242)
        self.assertEqual([call[0] for call in recorder.calls], ["POST", "GET", "DELETE"])
        self.assertEqual(recorder.calls[0][1], "/api/v1/user/token/generate")
        self.assertEqual(recorder.calls[0][2], {"expires_in_days": 1})
        self.assertEqual(recorder.calls[1][1], "/api/v1/user/token/list")
        self.assertEqual(recorder.calls[2][1], "/api/v1/user/token/4242")
        self.assertEqual(recorder.calls[2][2], None)
        self.assertEqual(rev.mask_listed_token(UUID_TOKEN), UUID_MASK)
        self.assertEqual(
            rev.resolve_access_token_id(common([{"id": 7, "token": UUID_MASK}]), UUID_TOKEN, created_id=7),
            7,
        )
        with self.assertRaises(AssertionError):
            rev.resolve_access_token_id(common([{"id": 1, "token": "other"}]), UUID_TOKEN)
        with self.assertRaises(AssertionError):
            rev.resolve_access_token_id(common([{"id": "one", "token": UUID_MASK}]), UUID_TOKEN)
        with self.assertRaises(AssertionError):
            rev.resolve_access_token_id(common([{"id": True, "token": UUID_MASK}]), UUID_TOKEN)
        with self.assertRaises(AssertionError):
            rev.resolve_access_token_id([{"id": 17, "token": "******"}], "dltest-token-value")
        with self.assertRaises(AssertionError):
            rev.resolve_access_token_id(common([{"id": 17, "token": "******"}]), UUID_TOKEN)
        with self.assertRaises(AssertionError):
            rev.resolve_access_token_id(
                common([{"id": 1, "token": UUID_MASK}, {"id": 2, "token": UUID_MASK}]),
                UUID_TOKEN,
            )
        with self.assertRaises(AssertionError):
            rev.resolve_access_token_id({"req_result": False, "data": [{"id": 7, "token": UUID_MASK}]}, UUID_TOKEN)

        class FailedList(Recorder):
            def __call__(self, method, path, body):
                if method == "GET" and path == "/api/v1/user/token/list":
                    self.calls.append((method, path, body))
                    return {"status": 500, "body": common([{"id": 4242, "token": listed_mask(self.token)}])}
                return Recorder.__call__(self, method, path, body)

        failed = FailedList()
        with self.assertRaises(AssertionError):
            rev._case_access_token(self.plan(), failed)
        self.assertEqual([call[0] for call in failed.calls if call[0] == "DELETE"], [])

        class BoolId(Recorder):
            def __call__(self, method, path, body):
                if method == "GET" and path == "/api/v1/user/token/list":
                    self.calls.append((method, path, body))
                    return {"status": 200, "body": common([{"id": True, "token": listed_mask(self.token)}])}
                return Recorder.__call__(self, method, path, body)

        bad = BoolId()
        with self.assertRaises(AssertionError):
            rev._case_access_token(self.plan(), bad)
        self.assertEqual([call[0] for call in bad.calls if call[0] == "DELETE"], [])

        class WrongRow(Recorder):
            def __call__(self, method, path, body):
                if method == "POST" and path == "/api/v1/user/token/generate":
                    self.calls.append((method, path, body))
                    return {"status": 200, "body": common(self.token)}
                if method == "GET" and path == "/api/v1/user/token/list":
                    self.calls.append((method, path, body))
                    return {"status": 200, "body": common([{"id": 17, "token": "******"}])}
                return Recorder.__call__(self, method, path, body)

        wrong = WrongRow()
        with self.assertRaises(AssertionError):
            rev._case_access_token(self.plan(), wrong)
        self.assertEqual([call[0] for call in wrong.calls if call[0] == "DELETE"], [])

        guard = CookieGuard()
        token_outcome = rev._case_access_token(self.plan(), guard)
        self.assertEqual(token_outcome["id"], 4242)
        self.assertTrue(guard.calls)
        self.assertEqual(guard.calls[0][2].get("Cookie"), SESSION_COOKIE)
        self.assertNotIn("Authorization", guard.calls[0][2])
        bare_guard = CookieGuard()
        with self.assertRaises(AssertionError):
            rev._case_access_token(self.plan(auth={"token": "dltest-auth-token"}), bare_guard)
        self.assertEqual(bare_guard.calls[0][2].get("Cookie"), None)
        self.assertEqual([call[0] for call in bare_guard.calls if call[0] == "DELETE"], [])

    def test_dl17_tag_delete_200_and_oci_upload_delete_204(self):
        recorder = Recorder()
        self.assertEqual(rev._case_tag_delete(self.plan(), recorder)["status"], 200)
        self.assertEqual(rev._case_oci_upload(self.plan(), recorder)["status"], 204)
        deletes = [call for call in recorder.calls if call[0] == "DELETE"]
        self.assertEqual(len(deletes), 2)
        self.assertTrue(deletes[0][1].startswith("/api/v1/tags/dltest-"))
        self.assertEqual(deletes[1][1], "/v2/project/blobs/uploads/dltest-upload-uuid")

        class Partial(Recorder):
            def __call__(self, method, path, body):
                if method == "DELETE" and path.startswith("/api/v1/tags/"):
                    self.calls.append((method, path, body))
                    return {"status": 204, "body": common({})}
                return Recorder.__call__(self, method, path, body)

        with self.assertRaises(AssertionError):
            rev._case_tag_delete(self.plan(), Partial())

        class NoUuid(Recorder):
            def __call__(self, method, path, body):
                if method == "POST" and path.endswith("/blobs/uploads/"):
                    self.calls.append((method, path, body))
                    return {"status": 500, "headers": {}, "body": None}
                return Recorder.__call__(self, method, path, body)

        failed = NoUuid()
        with self.assertRaises(AssertionError):
            rev._case_oci_upload(self.plan(), failed)
        self.assertEqual([call[0] for call in failed.calls if call[0] == "DELETE"], [])

        class FailedCreate(Recorder):
            def __call__(self, method, path, body):
                if method == "POST" and path == "/api/v1/tags":
                    self.calls.append((method, path, body))
                    return {"status": 200, "body": {"req_result": False, "data": None}}
                return Recorder.__call__(self, method, path, body)

        refused = FailedCreate()
        with self.assertRaises(AssertionError):
            rev._case_tag_delete(self.plan(), refused)
        self.assertEqual([call[0] for call in refused.calls if call[0] == "DELETE"], [])

    def test_dl17_intent_log_written_before_create_in_0700_dir(self):
        recorder = Recorder()
        observed = []

        def watching(method, path, body):
            log = Path(self.root, rev.INTENT_FILE_NAME)
            observed.append(log.exists() and log.read_text(encoding="utf-8").strip() != "")
            return recorder(method, path, body)

        outcome = rev._case_intent_log(self.plan(), watching)
        self.assertTrue(observed and observed[0])
        self.assertEqual([call[0] for call in recorder.calls], ["POST", "DELETE"])
        log = rev.IntentLog(self.root)
        self.assertEqual(stat.S_IMODE(log.root.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(log.path.stat().st_mode), 0o600)
        entries = log.entries()
        self.assertEqual(entries[-1]["asset"], outcome["asset"])
        self.assertTrue(entries[-1]["asset"].startswith("dltest-"))
        self.assertTrue(str(entries[-1]["at"]).strip())
        writer = rev.ReversibleWriter(recorder, log)
        with self.assertRaises(rev.ModeGateError) as raised:
            writer.send("POST", "/api/v1/tags", {"name": "dltest-x"})
        self.assertEqual(raised.exception.code, "CREATE_WITHOUT_INTENT")
        before = list(recorder.calls)
        with self.assertRaises(rev.ModeGateError) as raised:
            writer.create("/outside", {}, {"asset": "dltest-x", "resource": "artifact"})
        self.assertEqual(raised.exception.code, "WRITE_NOT_WHITELISTED")
        self.assertEqual(recorder.calls, before)
        with self.assertRaises(rev.ModeGateError) as raised:
            writer.delete("/outside", 204)
        self.assertEqual(raised.exception.code, "WRITE_NOT_WHITELISTED")
        self.assertEqual(recorder.calls, before)
        with self.assertRaises(rev.ModeGateError) as raised:
            log.record({"asset": "other-marker", "resource": "tag"})
        self.assertEqual(raised.exception.code, "INTENT_ASSET_REQUIRED")
        loose = tempfile.mkdtemp(prefix="dltest-loose-")
        os.chmod(loose, 0o755)
        try:
            with self.assertRaises(rev.ModeGateError) as raised:
                rev.IntentLog(loose).prepare()
            self.assertEqual(raised.exception.code, "INTENT_DIR_MODE")
        finally:
            os.chmod(loose, 0o700)
            os.rmdir(loose)
        wide = Path(self.root, "wide")
        wide.mkdir()
        os.chmod(wide, 0o700)
        leaked = wide / rev.INTENT_FILE_NAME
        leaked.write_text("{}\n", encoding="utf-8")
        os.chmod(leaked, 0o644)
        with self.assertRaises(rev.ModeGateError) as raised:
            rev.IntentLog(wide).record({"asset": "dltest-wide", "resource": "tag"})
        self.assertEqual(raised.exception.code, "INTENT_FILE_MODE")
        partial = Path(self.root, "partial")
        partial.mkdir()
        os.chmod(partial, 0o700)
        tail = partial / rev.INTENT_FILE_NAME
        tail.write_text('{"asset":"dltest-partial"}', encoding="utf-8")
        os.chmod(tail, 0o600)
        with self.assertRaises(rev.ModeGateError) as raised:
            rev.IntentLog(partial).record({"asset": "dltest-next", "resource": "tag"})
        self.assertEqual(raised.exception.code, "INTENT_PARTIAL_TAIL")
        self.assertEqual(tail.read_text(encoding="utf-8"), '{"asset":"dltest-partial"}')

        class FailedIntent(Recorder):
            def __call__(self, method, path, body):
                if method == "POST" and path == "/api/v1/tags":
                    self.calls.append((method, path, body))
                    return {"status": 200, "body": {"req_result": False, "data": None}}
                return Recorder.__call__(self, method, path, body)

        refused = FailedIntent()
        with self.assertRaises(AssertionError):
            rev._case_intent_log(self.plan(), refused)
        self.assertEqual([call[0] for call in refused.calls if call[0] == "DELETE"], [])

        class WrongName(Recorder):
            def __call__(self, method, path, body):
                if method == "POST" and path == "/api/v1/tags":
                    self.calls.append((method, path, body))
                    return {"status": 200, "body": common({"name": "dltest-other"})}
                return Recorder.__call__(self, method, path, body)

        mismatched = WrongName()
        with self.assertRaises(AssertionError):
            rev._case_intent_log(self.plan(), mismatched)
        self.assertEqual([call[0] for call in mismatched.calls if call[0] == "DELETE"], [])

        dup_root = Path(self.root, "dup")
        dup_root.mkdir()
        os.chmod(dup_root, 0o700)
        dup_log = rev.IntentLog(dup_root)
        dup_writer = rev.ReversibleWriter(Recorder(), dup_log)
        dup_writer.create("/api/v1/tags", {"name": "dltest-same", "target": "HEAD"},
                          {"asset": "dltest-same", "resource": "tag"})
        with self.assertRaises(rev.ModeGateError) as raised:
            dup_writer.create("/api/v1/tags", {"name": "dltest-same", "target": "HEAD"},
                              {"asset": "dltest-same", "resource": "tag"})
        self.assertEqual(raised.exception.code, "INTENT_DUPLICATE_ASSET")
        self.assertEqual(len([call for call in dup_writer.calls if call[0] == "POST"]), 1)

        fsyncs = []
        real_fsync = os.fsync

        def spy(fd):
            fsyncs.append(fd)
            return real_fsync(fd)

        spy_root = Path(self.root, "fsync")
        spy_root.mkdir()
        os.chmod(spy_root, 0o700)
        with mock.patch.object(rev.os, "fsync", side_effect=spy):
            rev.IntentLog(spy_root).record({"asset": "dltest-fsync", "resource": "tag"})
        self.assertGreaterEqual(len(fsyncs), 2)

        short_root = Path(self.root, "short")
        short_root.mkdir()
        os.chmod(short_root, 0o700)
        short_log = rev.IntentLog(short_root)
        short_log.record({"asset": "dltest-keep", "resource": "tag"})
        before = short_log.path.read_bytes()
        writes = {"n": 0}
        real_write = os.write

        def flaky(fd, data):
            writes["n"] += 1
            if writes["n"] == 1:
                return real_write(fd, data[:1])
            raise OSError(28, "No space left on device")

        with mock.patch.object(rev.os, "write", side_effect=flaky):
            with self.assertRaises(OSError):
                short_log.record({"asset": "dltest-short", "resource": "tag"})
        self.assertEqual(short_log.path.read_bytes(), before)
        self.assertEqual(short_log.entries()[-1]["asset"], "dltest-keep")

        read_root = Path(self.root, "readfail")
        read_root.mkdir()
        os.chmod(read_root, 0o700)
        read_log = rev.IntentLog(read_root)
        read_log.record({"asset": "dltest-first", "resource": "tag"})
        before_read = read_log.path.read_bytes()
        with mock.patch.object(read_log, "_read_locked", side_effect=OSError(5, "I/O error")):
            with self.assertRaises(OSError):
                read_log.record({"asset": "dltest-next", "resource": "tag"})
        self.assertEqual(read_log.path.read_bytes(), before_read)
        self.assertEqual(read_log.entries()[-1]["asset"], "dltest-first")

    def test_dl17_default_intent_root_is_persistent(self):
        project = Path(self.root) / "project"
        plan = runner.plan_from_config({
            "mode": "megaui",
            "targets": {"core": "http://127.0.0.1:9000"},
            "auth": {"token": "dltest-auth-token", "cookie": SESSION_COOKIE},
            "state_dir": str(project),
        })
        self.assertEqual(plan.get("state_dir"), str(project))
        root = rev.default_intent_root(plan)
        self.assertEqual(root, str(project / rev.DEFAULT_INTENT_DIRNAME))
        self.assertNotEqual(Path(root), Path.cwd() / rev.DEFAULT_INTENT_DIRNAME)
        bare = make_plan(targets={"core": "http://127.0.0.1:9000"},
                         auth={"token": "dltest-auth-token", "cookie": SESSION_COOKIE})
        with self.assertRaises(rev.ModeGateError) as caught:
            rev.default_intent_root(bare)
        self.assertEqual(caught.exception.code, "INTENT_ROOT_REQUIRED")
        project.mkdir()
        os.chmod(project, 0o755)
        log, _writer = rev._writer(plan, Recorder())
        log.prepare()
        self.assertTrue(Path(root).is_dir())
        self.assertEqual(stat.S_IMODE(Path(root).stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(project.stat().st_mode), 0o755)
        explicit = rev.default_intent_root(self.plan())
        self.assertEqual(explicit, self.root)

    def test_dl17_token_never_printed_in_plaintext(self):
        handle = rev.SecretHandle("dltest-plaintext-value")
        self.assertEqual(str(handle), rev.REDACTED)
        self.assertEqual(repr(handle), rev.REDACTED)
        self.assertNotIn("dltest-plaintext-value", str(handle))
        rendered = rev.redact("token=" + handle.reveal(), [handle])
        self.assertNotIn("dltest-plaintext-value", rendered)
        self.assertIn(rev.REDACTED, rendered)
        outcome = rev._case_token_redaction(self.plan(), Recorder())
        self.assertTrue(outcome["redacted"])

        sentinel = UUID_TOKEN

        class LeakyList(Recorder):
            def __call__(self, method, path, body):
                if method == "GET" and path == "/api/v1/user/token/list":
                    self.calls.append((method, path, body))
                    raise ValueError(self.token)
                return Recorder.__call__(self, method, path, body)

        stream = io.StringIO()
        summary = runner.run_mode(self.plan(), "reversible-write", transport=LeakyList(sentinel), stream=stream)
        blob = stream.getvalue() + json.dumps(summary)
        self.assertNotIn(sentinel, blob)
        events = list(runner.result_events(summary, "dltest-run"))
        self.assertNotIn(sentinel, json.dumps(events))
        token_row = [row for row in summary["cases"] if row["case"] == "reversible.access_token"][0]
        self.assertEqual(token_row["status"], "fail")
        self.assertNotIn(sentinel, token_row.get("detail", ""))

        class LeakyGenerate(Recorder):
            def __call__(self, method, path, body):
                if method == "POST" and path == "/api/v1/user/token/generate":
                    Recorder.__call__(self, method, path, body)
                    raise ValueError(self.token)
                return Recorder.__call__(self, method, path, body)

        gen_stream = io.StringIO()
        gen_summary = runner.run_mode(self.plan(), "reversible-write", transport=LeakyGenerate(sentinel), stream=gen_stream)
        gen_blob = gen_stream.getvalue() + json.dumps(gen_summary)
        self.assertNotIn(sentinel, gen_blob)
        gen_events = list(runner.result_events(gen_summary, "dltest-run"))
        self.assertNotIn(sentinel, json.dumps(gen_events))
        gen_row = [row for row in gen_summary["cases"] if row["case"] == "reversible.access_token"][0]
        self.assertEqual(gen_row["status"], "fail")
        self.assertNotIn(sentinel, gen_row.get("detail", ""))
        self.assertEqual(gen_row.get("detail"), rev.TOKEN_GENERATE_FAILED)

    def test_dl17_cli_gate_open_requires_persistent_intent_root(self):
        self.assertTrue(rev.CLI_ENABLED)
        self.assertTrue(rev.PUBLIC_CLI_OPEN)
        self.assertIn(128, rev.DELIVERED_CLOSURES)
        self.assertTrue(rev.cli_gate())
        out = io.StringIO()
        code = runner.main(["--mode=reversible-write", "--json"],
                           stdin=io.StringIO(json.dumps({"mode": "megaui"})), stdout=out)
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out.getvalue())["error"]["code"], "INTENT_ROOT_REQUIRED")
        dry = io.StringIO()
        self.assertEqual(runner.main(["--mode=reversible-write", "--dry-run", "--json"],
                                     stdin=io.StringIO(json.dumps({"mode": "megaui", "auth": {"token": "x"}})), stdout=dry), 0)
        self.assertEqual(json.loads(dry.getvalue())["mode"], "reversible-write")
        conflict = io.StringIO()
        code = runner.main(["--dry-run", "--post-deploy", "--json"],
                           stdin=io.StringIO(json.dumps({"mode": "megaui"})), stdout=conflict)
        self.assertEqual(code, 2)
        self.assertIn("dry-run", conflict.getvalue())

    def test_dl17_cli_and_installer_are_wired(self):
        source = (ROOT / "scripts/deploy_local/sh_40_ops.sh").read_text(encoding="utf-8")
        self.assertIn("dl_test_reversible()", source)
        self.assertIn("dl_ops_module test_runner --mode=reversible-write", source)
        installer = (ROOT / "deploy-local.sh").read_text(encoding="utf-8")
        self.assertIn("dl_test_reversible()", installer)
        self.assertIn("test_reversible", installer)
        stderr = io.StringIO()
        rc = app.cli_main(["test", "--mode=reversible-write"], stdout=io.StringIO(), stderr=stderr, environ={}, stage=17)
        self.assertEqual(rc, 78)
        self.assertEqual(json.loads(stderr.getvalue())["error"]["code"], "REVERSIBLE_WRITE_NOT_YET_ENABLED")
        stdout = io.StringIO()
        stderr = io.StringIO()
        rc = app.cli_main(["test", "--mode=reversible-write", "--dry-run", "--json"],
                          stdout=stdout, stderr=stderr, environ={})
        self.assertEqual(rc, 0, stderr.getvalue())
        self.assertEqual(stderr.getvalue(), "")
        preview = json.loads(stdout.getvalue())
        self.assertEqual(preview["mode"], "reversible-write")
        self.assertTrue(preview["dryRun"])
        self.assertIn("reversible.gpg_key", {row["case"] for row in preview["cases"]})
        dry = io.StringIO()
        self.assertEqual(runner.main(["--mode=reversible-write", "--dry-run", "--json"],
                                     stdin=io.StringIO(json.dumps({"mode": "megaui", "auth": {"token": "x"}})),
                                     stdout=dry), 0)
        self.assertEqual(json.loads(dry.getvalue())["mode"], "reversible-write")
        stderr = io.StringIO()
        rc = app.cli_main(["test", "--dry-run", "--post-deploy"], stdout=io.StringIO(), stderr=stderr, environ={})
        self.assertNotEqual(rc, 0)
        self.assertIn("UNKNOWN_ARGUMENT", stderr.getvalue())

    def test_dl17_zero_skip_guard(self):
        tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
        empty = []
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, ast.FunctionDef) and item.name.startswith("test_"):
                        if not any(isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute) and child.func.attr.startswith("assert") for child in ast.walk(item)):
                            empty.append(item.name)
        self.assertEqual(empty, [])
        self.assertGreaterEqual(len([name for name in dir(self) if name.startswith("test_")]), 10)

    def test_dl17_four_argument_transport_receives_base_url(self):
        seen = []

        def transport(method, url, headers, body):
            seen.append((method, url, dict(headers), body))
            if method == "POST" and url.endswith("/api/v1/tags"):
                payload = json.loads(body.decode("utf-8"))
                return {"status": 200, "body": common({"name": payload["name"]})}
            if method == "DELETE" and "/api/v1/tags/" in url:
                return {"status": 200, "body": common({})}
            return {"status": 404, "body": common(None)}

        outcome = rev._case_tag_delete(self.plan(), transport)
        self.assertEqual(outcome["status"], 200)
        self.assertTrue(seen[0][1].startswith("http://127.0.0.1:9000/api/v1/tags"))
        self.assertEqual(seen[0][2].get("Authorization"), "Bearer dltest-auth-token")
        self.assertIsInstance(seen[0][3], (bytes, bytearray))
        self.assertEqual(rev.auth_headers(self.plan(), path="/api/v1/user/token/generate").get("Cookie"), SESSION_COOKIE)
        self.assertEqual(rev.auth_headers(self.plan(), path="/api/v1/tags").get("Authorization"), "Bearer dltest-auth-token")
        self.assertEqual(rev.auth_headers(self.plan(auth={"token": "dltest-auth-token"}), path="/api/v1/user/token/list"), {})


if __name__ == "__main__":
    unittest.main()
