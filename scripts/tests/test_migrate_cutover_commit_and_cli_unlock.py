"""DL-98: promotable activation after committing and the COMMITTED commit."""
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import backup_restore as br
from deploy_local.py import manifest as mf
from deploy_local.py import migrator as mg

PROMOTABLE = "promotable-a"
OFFICIAL = "mega2.example.test"


class RebindRunner:
    def __init__(self, *, rebound=True, address=OFFICIAL):
        self.rebound = rebound
        self.address = address
        self.calls = []

    def run(self, argv):
        self.calls.append(list(argv))
        if argv[-1] == "--help":
            return 0, "usage: rebind-storage-identity", ""
        if "rebind-storage-identity" in argv:
            return 0, json.dumps({"rebound": self.rebound, "target_server_address": self.address}), ""
        return 1, "", "unexpected"


def production_rebind(address, *, bound=True, rebound=True, reported=None):
    identity = {"has_mst2_physical_identity_binding": bound}
    target = {"kind": "gc06_stub", "depends_on_dl07": True, "server_address": address}
    runner = RebindRunner(rebound=rebound, address=reported or address)
    return br.final_production_rebind(
        runner, identity, target, target_server_address=address, image="mega2:verify-clone",
    )


def write_state(root, state, *, generation=3, grant=None, payload=True, **extra):
    base = Path(root)
    authority = base / "authority"
    authority.mkdir(mode=0o700, parents=True, exist_ok=True)
    promotable = base / "promotable"
    active = base / "active"
    if payload:
        payload_dir = promotable / "var" / "lib" / "mega2"
        payload_dir.mkdir(parents=True, exist_ok=True)
        (payload_dir / "payload.txt").write_text("bound-payload\n", encoding="utf-8")
    document = {
        "manifest_version": 1,
        "project": "mega2",
        "deployment_id": "dep-tgt",
        "generation": generation,
        "authority_tx_id": 5,
        "challenge_state": state,
        "active_grant": grant,
        "promotable_active": False,
        "cutover_binding": {
            "grant_tx_id": "grant-0001",
            "issued_at_utc": "2026-12-17T08:00:00Z",
            "expires_at_utc": "2026-12-17T09:00:00Z",
            "receipt_sha256": "ab" * 32,
            "promotable_id": PROMOTABLE,
        },
    }
    document.update(extra)
    path = authority / mf.MANIFEST_NAME
    path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)
    return path, authority, promotable, active


def activate(path, promotable, active, **kwargs):
    options = {
        "official_address": OFFICIAL,
        "rebind": lambda address: production_rebind(address),
        "promotable_root": promotable,
        "active_root": active,
    }
    options.update(kwargs)
    return mg.activate_promotable(path, **options)


class D98PromotableCommitTests(unittest.TestCase):
    """DL-98: active promotable, COMMITTED, stable generation, official rebind."""

    def test_dl98_promotable_activates_only_after_committing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _authority, promotable, active = write_state(tmp, "PENDING")
            with self.assertRaises(mg.MigrateError) as caught:
                activate(path, promotable, active)
            self.assertEqual(caught.exception.code, "PROMOTABLE_NOT_COMMITTING")
            self.assertFalse(mf.load_manifest(path).get("promotable_active"))
            self.assertEqual(mf.load_manifest(path)["challenge_state"], "PENDING")
            self.assertFalse((active / "var" / "lib" / "mega2").exists())

    def test_dl98_committed_is_synced_durably(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _authority, promotable, active = write_state(tmp, "committing", grant={"id": "leftover"})
            order = []

            def rebind(address):
                order.append(("rebind", address, mf.load_manifest(path)["challenge_state"]))
                return production_rebind(address)

            def start(payload):
                order.append(("start", mf.load_manifest(path)["challenge_state"], payload))

            with mock.patch.object(mf, "sync_manifest_durable", wraps=mf.sync_manifest_durable) as synced:
                result = activate(path, promotable, active, rebind=rebind, start=start)
            self.assertGreaterEqual(synced.call_count, 1)
            self.assertEqual(result["challenge_state"], "COMMITTED")
            self.assertEqual(result["missing_rebinds"], 0)
            self.assertFalse(result["reentry"])
            self.assertEqual(order[0][0], "rebind")
            self.assertEqual(order[0][2], "committing")
            self.assertEqual(order[1][0], "start")
            self.assertEqual(order[1][1], "COMMITTED")
            loaded = mf.load_manifest(path)
            self.assertEqual(loaded["challenge_state"], "COMMITTED")
            self.assertTrue(loaded["promotable_active"])
            self.assertIsNone(loaded["active_grant"])
            self.assertEqual(loaded["official_address"], OFFICIAL)
            self.assertEqual(Path(loaded["active_payload_root"]), active / "var" / "lib" / "mega2")
            self.assertEqual((active / "var" / "lib" / "mega2" / "payload.txt").read_text(encoding="utf-8"),
                             "bound-payload\n")
            self.assertEqual(order[1][2], loaded["active_payload_root"])
            self.assertFalse(mf.pending_sync(path))
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_dl98_committed_reentry_does_not_bump_generation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _authority, promotable, active = write_state(tmp, "committing", generation=3)
            first = activate(path, promotable, active)
            self.assertEqual(first["generation"], 3)
            self.assertEqual(first["bumped"], 0)
            second = activate(path, promotable, active)
            self.assertTrue(second["reentry"])
            self.assertEqual(second["bumped"], 0)
            self.assertEqual(second["generation"], 3)
            self.assertEqual(second["official_address"], OFFICIAL)
            self.assertTrue(second["promotable_active"])
            self.assertEqual(mf.current_generation(mf.load_manifest(path)), 3)

    def test_dl98_final_start_has_zero_missing_official_rebinds(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _authority, promotable, active = write_state(tmp, "committing", generation=4)
            started = []

            def start(payload):
                started.append(payload)

            with self.assertRaises(mg.MigrateError) as caught:
                activate(path, promotable, active,
                         rebind=lambda address: production_rebind(address, rebound=False),
                         start=start)
            self.assertEqual(caught.exception.code, "OFFICIAL_REBIND_MISSING")
            self.assertEqual(started, [])
            self.assertEqual(mf.load_manifest(path)["challenge_state"], "committing")
            result = activate(path, promotable, active, start=start)
            self.assertEqual(result["missing_rebinds"], 0)
            self.assertEqual(len(started), 1)
            self.assertEqual(mf.current_generation(mf.load_manifest(path)), 4)

    def test_dl98_missing_official_address_does_not_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _authority, promotable, active = write_state(tmp, "committing")
            started = []
            with self.assertRaises(mg.MigrateError) as caught:
                activate(path, promotable, active, official_address="   ",
                         start=lambda payload: started.append(payload))
            self.assertEqual(caught.exception.code, "OFFICIAL_ADDRESS_REQUIRED")
            self.assertEqual(started, [])
            self.assertEqual(mf.load_manifest(path)["challenge_state"], "committing")
            self.assertFalse(mf.load_manifest(path).get("promotable_active"))

    def test_dl98_reentry_address_mismatch_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _authority, promotable, active = write_state(tmp, "committing", generation=3)
            activate(path, promotable, active)
            before = path.read_bytes()
            with self.assertRaises(mg.MigrateError) as caught:
                activate(path, promotable, active, official_address="other.example.test")
            self.assertEqual(caught.exception.code, "OFFICIAL_ADDRESS_MISMATCH")
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(mf.current_generation(mf.load_manifest(path)), 3)

    def test_dl98_busy_locks_refuse_activation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, authority, promotable, active = write_state(tmp, "committing")
            handles = mg.acquire_dual_locks(authority, path)
            try:
                with self.assertRaises(mg.MigrateError) as caught:
                    activate(path, promotable, active)
                self.assertEqual(caught.exception.code, "TARGET_LOCKS_BUSY")
                self.assertEqual(mf.load_manifest(path)["challenge_state"], "committing")
            finally:
                mg.release_dual_locks(handles)

    def test_dl98_cutover_clis_stay_closed(self):
        self.assertFalse(mg.MIGRATE_CUTOVER_EXPORT_CLI_OPEN)
        self.assertFalse(mg.MIGRATE_AUTHORIZE_CUTOVER_CLI_OPEN)
        self.assertFalse(mg.MIGRATE_CUTOVER_CLI_OPEN)
        for argv in (
            ["export", "--intent=cutover", "/nonexistent.tar"],
            ["authorize-cutover"],
            ["import", "--intent=cutover", "/nonexistent.tar"],
            ["cutover"],
        ):
            out, err = io.StringIO(), io.StringIO()
            self.assertEqual(mg.migrate_cli(argv, out=out, err=err), 2, argv)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_CUTOVER_NOT_YET_ENABLED")
        self.assertEqual(mg.COMMITTED_STATE, "COMMITTED")

    def test_dl98_unfinished_stage3_refuses_activation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, authority, promotable, active = write_state(tmp, "committing")
            mf.sync_marker(path).write_text("pending\n", encoding="utf-8")
            secret = authority / mg.REVOKE_SECRET_NAME
            secret.write_text("{}", encoding="utf-8")
            events = []
            with self.assertRaises(mg.MigrateError) as caught:
                activate(path, promotable, active,
                         rebind=lambda address: events.append("rebind") or production_rebind(address),
                         start=lambda payload: events.append("start"))
            self.assertEqual(caught.exception.code, "STAGE3_RECOVERY_REQUIRED")
            self.assertEqual(events, [])
            self.assertTrue(secret.exists())
            self.assertEqual(mf.load_manifest(path)["challenge_state"], "committing")
            self.assertFalse((active / "var" / "lib" / "mega2").exists())

    def test_dl98_missing_or_failed_payload_switch_does_not_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _authority, promotable, active = write_state(tmp, "committing", payload=False)
            with self.assertRaises(mg.MigrateError) as caught:
                activate(path, promotable, active)
            self.assertEqual(caught.exception.code, "PROMOTABLE_PAYLOAD_REQUIRED")
            self.assertEqual(mf.load_manifest(path)["challenge_state"], "committing")
            path, _authority, promotable, active = write_state(Path(tmp) / "wrong", "committing")
            (promotable / "var" / "lib" / "mega2" / "payload.txt").unlink()
            (promotable / "var" / "lib" / "mega2").rmdir()

            def broken_switch(promotable_root, active_root, *, promotable_id):
                raise OSError("switch failed")

            with self.assertRaises(mg.MigrateError) as failed:
                activate(path, promotable, active, switch=broken_switch)
            self.assertEqual(failed.exception.code, "PROMOTABLE_SWITCH_FAILED")
            self.assertEqual(mf.load_manifest(path)["challenge_state"], "committing")
            self.assertFalse(mf.load_manifest(path).get("promotable_active"))

    def test_dl98_failed_commit_does_not_replay_start_at_another_address(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _authority, promotable, active = write_state(tmp, "committing")
            started = []
            replaces = {"n": 0}
            real_replace = os.replace

            def fail_committed_replace(src, dst):
                replaces["n"] += 1
                if replaces["n"] >= 2:
                    raise OSError("before replace")
                return real_replace(src, dst)

            with self.assertRaises(mg.MigrateError) as caught:
                activate(path, promotable, active, official_address="a.example.test",
                         rebind=lambda address: production_rebind(address),
                         start=lambda payload: started.append("A"),
                         replace=fail_committed_replace)
            self.assertEqual(caught.exception.code, "COMMITTED_SYNC_PENDING")
            self.assertEqual(started, [])
            self.assertEqual(mf.load_manifest(path)["challenge_state"], "committing")
            self.assertEqual(mf.load_manifest(path)["official_address"], "a.example.test")
            with self.assertRaises(mg.MigrateError) as replay:
                activate(path, promotable, active, official_address="b.example.test",
                         rebind=lambda address: production_rebind(address),
                         start=lambda payload: started.append("B"))
            self.assertEqual(replay.exception.code, "OFFICIAL_ADDRESS_MISMATCH")
            self.assertEqual(started, [])

    def test_dl98_directory_sync_failure_recovers_without_early_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _authority, promotable, active = write_state(tmp, "committing")
            started = []
            calls = {"n": 0}

            def flaky_dir_sync(parent):
                calls["n"] += 1
                if calls["n"] >= 2:
                    raise OSError("dir sync failed")
                mf.fsync_dir(parent)

            with self.assertRaises(mg.MigrateError) as caught:
                activate(path, promotable, active, dir_sync=flaky_dir_sync,
                         start=lambda payload: started.append(payload))
            self.assertEqual(caught.exception.code, "COMMITTED_SYNC_PENDING")
            self.assertEqual(started, [])
            result = activate(path, promotable, active, start=lambda payload: started.append(payload))
            self.assertEqual(result["challenge_state"], "COMMITTED")
            self.assertEqual(len(started), 1)
            self.assertEqual(mf.load_manifest(path)["challenge_state"], "COMMITTED")
            self.assertFalse(mf.pending_sync(path))

    def test_dl98_rebind_none_and_wrong_target_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _authority, promotable, active = write_state(tmp, "committing")
            started = []
            with self.assertRaises(mg.MigrateError) as missing:
                activate(path, promotable, active, rebind=None, start=lambda payload: started.append(payload))
            self.assertEqual(missing.exception.code, "OFFICIAL_REBIND_MISSING")
            with self.assertRaises(mg.MigrateError) as wrong:
                activate(path, promotable, active,
                         rebind=lambda address: {
                             "required": True,
                             "target_server_address": "WRONG",
                             "document": {"rebound": True},
                         },
                         start=lambda payload: started.append(payload))
            self.assertEqual(wrong.exception.code, "OFFICIAL_ADDRESS_MISMATCH")
            self.assertEqual(started, [])
            self.assertEqual(mf.load_manifest(path)["challenge_state"], "committing")

    def test_dl98_unbound_archive_rebind_is_accepted(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _authority, promotable, active = write_state(tmp, "committing")
            result = activate(path, promotable, active,
                              rebind=lambda address: production_rebind(address, bound=False))
            self.assertEqual(result["challenge_state"], "COMMITTED")
            self.assertEqual(result["missing_rebinds"], 0)
            self.assertTrue(mf.load_manifest(path)["promotable_active"])

    def test_dl98_incomplete_committed_reentry_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _authority, promotable, active = write_state(
                tmp, "COMMITTED", promotable_active=False, official_address="",
            )
            before = path.read_bytes()
            with self.assertRaises(mg.MigrateError) as caught:
                activate(path, promotable, active)
            self.assertEqual(caught.exception.code, "COMMITTED_INCOMPLETE")
            self.assertEqual(path.read_bytes(), before)
            loaded = mf.load_manifest(path)
            self.assertFalse(loaded.get("promotable_active"))
            self.assertFalse(str(loaded.get("official_address") or "").strip())
