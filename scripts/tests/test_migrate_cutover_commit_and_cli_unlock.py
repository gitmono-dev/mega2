"""DL-98: promotable activation after committing and the COMMITTED commit."""
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import manifest as mf
from deploy_local.py import migrator as mg


def write_state(root, state, *, generation=3, schema=False, **extra):
    authority = Path(root) / "authority"
    authority.mkdir(mode=0o700, parents=True, exist_ok=True)
    if schema:
        document = mf.new_manifest("dep-tgt", "mega2", str(authority), generation=generation,
                                   challenge_state=state)
        document["authority_tx_id"] = 5
        document["promotable_active"] = False
    else:
        document = {
            "manifest_version": 1,
            "project": "mega2",
            "deployment_id": "dep-tgt",
            "generation": generation,
            "authority_tx_id": 5,
            "challenge_state": state,
            "active_grant": None,
            "promotable_active": False,
        }
    document.update(extra)
    path = authority / mf.MANIFEST_NAME
    path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)
    return path, authority


class D98PromotableCommitTests(unittest.TestCase):
    """DL-98: active promotable, COMMITTED, stable generation, official rebind."""

    def test_dl98_promotable_activates_only_after_committing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _authority = write_state(tmp, "PENDING")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.activate_promotable(path, official_address="mega2.example.test",
                                       rebind=lambda address: {"rebound": True})
            self.assertEqual(caught.exception.code, "PROMOTABLE_NOT_COMMITTING")
            self.assertFalse(mf.load_manifest(path).get("promotable_active"))
            self.assertEqual(mf.load_manifest(path)["challenge_state"], "PENDING")

    def test_dl98_committed_is_synced_durably(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _authority = write_state(tmp, "committing")
            order = []

            def rebind(address):
                order.append(("rebind", address))
                return {"rebound": True, "address": address}

            def start():
                order.append("start")

            result = mg.activate_promotable(path, official_address="mega2.example.test",
                                            rebind=rebind, start=start)
            self.assertEqual(result["challenge_state"], "COMMITTED")
            self.assertEqual(result["missing_rebinds"], 0)
            self.assertFalse(result["reentry"])
            self.assertEqual(order, [("rebind", "mega2.example.test"), "start"])
            loaded = mf.load_manifest(path)
            self.assertEqual(loaded["challenge_state"], "COMMITTED")
            self.assertTrue(loaded["promotable_active"])
            self.assertEqual(loaded["official_address"], "mega2.example.test")
            self.assertFalse(mf.pending_sync(path))
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_dl98_committed_reentry_does_not_bump_generation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _authority = write_state(tmp, "committing", generation=3)
            first = mg.activate_promotable(path, official_address="mega2.example.test",
                                           rebind=lambda address: {"rebound": True})
            self.assertEqual(first["generation"], 3)
            self.assertEqual(first["bumped"], 0)
            second = mg.activate_promotable(path, official_address="mega2.example.test",
                                            rebind=lambda address: {"rebound": True})
            self.assertTrue(second["reentry"])
            self.assertEqual(second["bumped"], 0)
            self.assertEqual(second["generation"], 3)
            self.assertEqual(mf.current_generation(mf.load_manifest(path)), 3)

    def test_dl98_final_start_has_zero_missing_official_rebinds(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _authority = write_state(tmp, "committing", generation=4)
            started = []

            def rebind(address):
                return {"rebound": False, "address": address}

            def start():
                started.append("start")

            with self.assertRaises(mg.MigrateError) as caught:
                mg.activate_promotable(path, official_address="mega2.example.test",
                                       rebind=rebind, start=start)
            self.assertEqual(caught.exception.code, "OFFICIAL_REBIND_MISSING")
            self.assertEqual(started, [])
            self.assertEqual(mf.load_manifest(path)["challenge_state"], "committing")
            result = mg.activate_promotable(path, official_address="mega2.example.test",
                                            rebind=lambda address: {"rebound": True},
                                            start=lambda: started.append("start"))
            self.assertEqual(result["missing_rebinds"], 0)
            self.assertEqual(started, ["start"])
            self.assertEqual(mf.current_generation(mf.load_manifest(path)), 4)

    def test_dl98_missing_official_address_does_not_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _authority = write_state(tmp, "committing")
            started = []
            with self.assertRaises(mg.MigrateError) as caught:
                mg.activate_promotable(path, official_address="",
                                       rebind=lambda address: {"rebound": True},
                                       start=lambda: started.append("start"))
            self.assertEqual(caught.exception.code, "OFFICIAL_ADDRESS_REQUIRED")
            self.assertEqual(started, [])
            self.assertEqual(mf.load_manifest(path)["challenge_state"], "committing")
            self.assertFalse(mf.load_manifest(path).get("promotable_active"))

    def test_dl98_reentry_address_mismatch_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _authority = write_state(tmp, "committing", generation=3)
            mg.activate_promotable(path, official_address="mega2.example.test",
                                   rebind=lambda address: {"rebound": True})
            before = path.read_bytes()
            with self.assertRaises(mg.MigrateError) as caught:
                mg.activate_promotable(path, official_address="other.example.test",
                                       rebind=lambda address: {"rebound": True})
            self.assertEqual(caught.exception.code, "OFFICIAL_ADDRESS_MISMATCH")
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(mf.current_generation(mf.load_manifest(path)), 3)

    def test_dl98_busy_locks_refuse_activation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, authority = write_state(tmp, "committing")
            handles = mg.acquire_dual_locks(authority, path)
            try:
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.activate_promotable(path, official_address="mega2.example.test",
                                           rebind=lambda address: {"rebound": True})
                self.assertEqual(caught.exception.code, "TARGET_LOCKS_BUSY")
                self.assertEqual(mf.load_manifest(path)["challenge_state"], "committing")
            finally:
                mg.release_dual_locks(handles)

    def test_dl98_cutover_clis_stay_closed(self):
        expectations = (
            (["export", "--intent=cutover", "/nonexistent.tar"], mg.MIGRATE_CUTOVER_EXPORT_CLI_OPEN,
             "CUTOVER_BUNDLE_REQUIRED"),
            (["authorize-cutover"], mg.MIGRATE_AUTHORIZE_CUTOVER_CLI_OPEN, "CUTOVER_GRANT_REQUIRED"),
            (["import", "--intent=cutover", "/nonexistent.tar"], mg.MIGRATE_CUTOVER_CLI_OPEN,
             "CUTOVER_BUNDLE_REQUIRED"),
        )
        for argv, gate_open, opened in expectations:
            out, err = io.StringIO(), io.StringIO()
            self.assertEqual(mg.migrate_cli(argv, out=out, err=err), 2, argv)
            observed = json.loads(err.getvalue())["error"]["code"]
            if gate_open:
                self.assertEqual(observed, opened)
            else:
                self.assertEqual(observed, "MIGRATE_CUTOVER_NOT_YET_ENABLED")
        self.assertEqual(mg.COMMITTED_STATE, "COMMITTED")


SEED = bytes(range(32))


def write_anchor(authority, payload='{"source":"anchor"}\n'):
    anchor = Path(authority) / "provenance" / "source-authority-anchor.json"
    anchor.parent.mkdir(parents=True, exist_ok=True)
    anchor.write_text(payload, encoding="utf-8")
    return anchor


class D153ResignAndNginxTests(unittest.TestCase):
    """DL-153: target re-sign, one generation bump, production nginx, migrated-out source."""

    def test_dl153_resigns_target_authority_after_committing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, authority = write_state(tmp, "PENDING")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.resign_after_committing(path, authority, seed=SEED)
            self.assertEqual(caught.exception.code, "RESIGN_BEFORE_COMMITTING")
            path, authority = write_state(Path(tmp) / "ready", "committing")
            write_anchor(authority)
            result = mg.resign_after_committing(path, authority, seed=SEED)
            written = json.loads((authority / ".mega2-authority.json").read_text(encoding="utf-8"))
            self.assertEqual(result["deployment_id"], "dep-tgt")
            self.assertEqual(written["deployment_id"], "dep-tgt")
            self.assertEqual(os.stat(authority / ".mega2-authority.json").st_mode & 0o777, 0o600)
            self.assertTrue(written["signature"])
            self.assertTrue(written["pubkey"])
            body = json.dumps({key: written[key] for key in ("schema", "deployment_id", "generation", "project", "authority_root")},
                              sort_keys=True, separators=(",", ":")).encode("utf-8")
            public = bytes.fromhex(written["pubkey"])
            signature = bytes.fromhex(written["signature"])
            self.assertEqual(public, mg.ed25519.public_key_from_seed(SEED))
            self.assertTrue(mg.ed25519.verify(public, mg.AUTHORITY_SIGNING_DOMAIN + body, signature))
            self.assertFalse(mg.ed25519.verify(public, body, signature))

    def test_dl153_resign_preserves_provenance_anchor(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, authority = write_state(tmp, "committing")
            anchor = write_anchor(authority)
            before = anchor.read_bytes()
            result = mg.resign_after_committing(path, authority, seed=SEED)
            self.assertTrue(result["anchor_unchanged"])
            self.assertEqual(anchor.read_bytes(), before)

    def test_dl153_resign_keeps_deployment_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, authority = write_state(tmp, "COMMITTED", deployment_id="dep-kept")
            write_anchor(authority, "{}\n")
            result = mg.resign_after_committing(path, authority, seed=SEED)
            written = json.loads((authority / ".mega2-authority.json").read_text(encoding="utf-8"))
            self.assertEqual(result["deployment_id"], "dep-kept")
            self.assertEqual(written["deployment_id"], "dep-kept")
            self.assertEqual(mf.load_manifest(path)["deployment_id"], "dep-kept")

    def test_dl153_resigns_pinned_images_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            _path, authority = write_state(tmp, "committing")
            written = mg.write_pinned_images_override(authority, project="mega2",
                                                     services={"mega2": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "website-db-init": "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"})
            text = Path(written["path"]).read_text(encoding="utf-8")
            self.assertIn("pull_policy: never", text)
            self.assertNotIn(":latest", text)
            self.assertIn("mega2-active/mega2/mega2:current", text)
            self.assertIn("mega2-active/mega2/website-db-init:current", text)
            self.assertEqual(os.stat(written["path"]).st_mode & 0o777, 0o600)

    def test_dl153_pinned_override_uses_pull_policy_never(self):
        with tempfile.TemporaryDirectory() as tmp:
            _path, authority = write_state(tmp, "COMMITTED")
            written = mg.write_pinned_images_override(authority, project="mega2", services={"mega2": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"})
            text = written["text"]
            self.assertEqual(text.count("pull_policy: never"), 1)
            self.assertNotIn(":latest", text)

    def test_dl153_cutover_committed_bumps_generation_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _authority = write_state(tmp, "committing", generation=2)
            with self.assertRaises(mg.MigrateError) as caught:
                mg.commit_cutover_committed(path)
            self.assertEqual(caught.exception.code, "CUTOVER_COMMITTED_REQUIRES_COMMITTED")
            path, _authority = write_state(Path(tmp) / "committed", "COMMITTED", generation=2)
            first = mg.commit_cutover_committed(path)
            self.assertEqual(first["previous"], 2)
            self.assertEqual(first["generation"], 3)
            self.assertEqual(first["bumped"], 1)
            self.assertEqual(mf.load_manifest(path)["challenge_state"], "cutover_committed")
            second = mg.commit_cutover_committed(path)
            self.assertTrue(second["reentry"])
            self.assertEqual(second["bumped"], 0)
            self.assertEqual(second["generation"], 3)

    def test_dl153_production_nginx_waits_for_committed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _authority = write_state(tmp, "committing")
            started = []
            with self.assertRaises(mg.MigrateError) as caught:
                mg.open_production_nginx(path, lambda: started.append("nginx"))
            self.assertEqual(caught.exception.code, "NGINX_BEFORE_COMMITTED")
            self.assertEqual(started, [])
            path, _authority = write_state(Path(tmp) / "committed", "COMMITTED")
            with self.assertRaises(mg.MigrateError) as intermediate:
                mg.open_production_nginx(path, lambda: started.append("early"))
            self.assertEqual(intermediate.exception.code, "NGINX_BEFORE_COMMITTED")
            self.assertEqual(started, [])
            committed = mg.commit_cutover_committed(path)
            self.assertEqual(committed["generation"], 4)
            opened = mg.open_production_nginx(path, lambda: started.append("nginx") or "nginx")
            self.assertTrue(opened["opened"])
            self.assertEqual(started, ["nginx"])
            marker = mf.sync_marker(path)
            marker.write_text("pending\n", encoding="utf-8")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.open_production_nginx(path, lambda: started.append("late"))
            self.assertEqual(caught.exception.code, "NGINX_BEFORE_COMMITTED")
            self.assertEqual(started, ["nginx"])

    def test_dl153_source_stays_migrated_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            clean, _authority = write_state(tmp, "clean")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.seal_source_migrated_out(clean)
            self.assertEqual(caught.exception.code, "SOURCE_NOT_MIGRATED_OUT")
            source, _authority = write_state(Path(tmp) / "source", "migrated-out", generation=6)
            sealed = mg.seal_source_migrated_out(source)
            self.assertEqual(sealed["challenge_state"], "migrated-out")
            self.assertEqual(sealed["generation"], 6)
            self.assertEqual(mf.load_manifest(source)["challenge_state"], "migrated-out")

    def test_dl153_missing_anchor_refuses_resign(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, authority = write_state(tmp, "committing")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.resign_after_committing(path, authority, seed=SEED)
            self.assertEqual(caught.exception.code, "PROVENANCE_ANCHOR_MISSING")
            self.assertFalse((authority / ".mega2-authority.json").exists())

    def test_dl153_pinned_override_refuses_before_committing(self):
        with tempfile.TemporaryDirectory() as tmp:
            _path, authority = write_state(tmp, "PENDING")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.write_pinned_images_override(authority, project="mega2", services={"mega2": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"})
            self.assertEqual(caught.exception.code, "RESIGN_BEFORE_COMMITTING")
            self.assertFalse((authority / "pinned-images-override.yml").exists())

    def test_dl153_cutover_clis_stay_closed(self):
        for argv in (["authorize-cutover"], ["export", "--intent=cutover", "/nonexistent.tar"],
                     ["import", "--intent=cutover", "/nonexistent.tar"]):
            out, err = io.StringIO(), io.StringIO()
            self.assertEqual(mg.migrate_cli(argv, out=out, err=err), 2)
            observed = json.loads(err.getvalue())["error"]["code"]
            if argv[0] == "authorize-cutover" and mg.MIGRATE_AUTHORIZE_CUTOVER_CLI_OPEN:
                self.assertEqual(observed, "CUTOVER_GRANT_REQUIRED")
            elif argv[0] != "authorize-cutover" and mg.MIGRATE_CUTOVER_CLI_OPEN:
                self.assertEqual(observed, "CUTOVER_BUNDLE_REQUIRED")
            else:
                self.assertEqual(observed, "MIGRATE_CUTOVER_NOT_YET_ENABLED")
        self.assertEqual(mg.CUTOVER_COMMITTED_STATE, "cutover_committed")

    def test_dl153_resign_rejects_a_different_target_and_preserves_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            left, _ = write_state(Path(tmp) / "a", "committing", deployment_id="A")
            _right, other = write_state(Path(tmp) / "b", "PENDING", deployment_id="B")
            write_anchor(other)
            before = write_anchor(other, '{"original":true}\n').read_bytes()
            with self.assertRaises(mg.MigrateError) as caught:
                mg.resign_after_committing(left, other, seed=SEED)
            self.assertEqual(caught.exception.code, "AUTHORITY_CONFLICT")
            self.assertEqual((other / "provenance" / "source-authority-anchor.json").read_bytes(), before)
            self.assertFalse((other / ".mega2-authority.json").exists())

    def test_dl153_pending_sync_blocks_both_artifact_replacements(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, authority = write_state(tmp, "committing", schema=True)
            write_anchor(authority)
            authority_file = authority / ".mega2-authority.json"
            override = authority / "pinned-images-override.yml"
            authority_file.write_text("old-authority\n", encoding="utf-8")
            override.write_text("old-override\n", encoding="utf-8")
            mf._write_pending_marker(path)
            with self.assertRaises(mg.MigrateError):
                mg.resign_after_committing(path, authority, seed=SEED)
            with self.assertRaises(mg.MigrateError):
                mg.write_pinned_images_override(authority, project="mega2", services={"mega2": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"})
            self.assertEqual(authority_file.read_text(encoding="utf-8"), "old-authority\n")
            self.assertEqual(override.read_text(encoding="utf-8"), "old-override\n")
            self.assertTrue(mf.pending_sync(path))

    def test_dl153_override_binds_project_and_preserves_image_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            _path, authority = write_state(tmp, "committing")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.write_pinned_images_override(authority, project="other", services={"mega2": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"})
            self.assertEqual(caught.exception.code, "AUTHORITY_CONFLICT")
            written = mg.write_pinned_images_override(authority, project="mega2",
                                                     services={"mega2": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "web": "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"})
            self.assertIn("x-mega2-image-id: sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", written["text"])
            self.assertIn("x-mega2-image-id: sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", written["text"])
            self.assertEqual(written["text"].count("pull_policy: never"), 2)

    def test_dl153_schema_commit_is_durable_and_reentry_does_not_increment(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, authority = write_state(tmp, "COMMITTED", generation=4, schema=True)
            calls = []

            def dir_sync(parent):
                calls.append(str(parent))
                return mf.fsync_dir(parent)

            mf._write_pending_marker(path)
            first = mg.commit_cutover_committed(path, dir_sync=dir_sync)
            self.assertEqual(first["generation"], 5)
            self.assertEqual(first["bumped"], 1)
            self.assertEqual(mf.load_manifest(path)["authority_tx_id"], 6)
            self.assertTrue(calls)
            second = mg.commit_cutover_committed(path, dir_sync=dir_sync)
            self.assertTrue(second["reentry"])
            self.assertEqual(second["bumped"], 0)
            self.assertEqual(mf.load_manifest(path)["authority_tx_id"], 6)

    def test_dl153_commit_with_seed_resigns_the_new_generation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, authority = write_state(tmp, "COMMITTED", generation=4)
            write_anchor(authority)
            result = mg.commit_cutover_committed(path, seed=SEED)
            self.assertEqual(result["generation"], 5)
            written = json.loads((authority / ".mega2-authority.json").read_text(encoding="utf-8"))
            self.assertEqual(written["generation"], 5)
            self.assertEqual(written["deployment_id"], "dep-tgt")
            self.assertEqual(written["project"], "mega2")

    def test_dl153_nginx_accepts_cutover_committed_and_serializes_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, authority = write_state(tmp, "cutover_committed")
            started = []
            opened = mg.open_production_nginx(path, lambda: started.append("nginx") or "ok")
            self.assertEqual(opened["nginx"], "ok")
            self.assertEqual(started, ["nginx"])
            mf._write_pending_marker(path)
            with self.assertRaises(mg.MigrateError):
                mg.open_production_nginx(path, lambda: started.append("late"))
            self.assertEqual(started, ["nginx"])
            handles = mg.acquire_dual_locks(authority, path)
            try:
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.open_production_nginx(path, lambda: started.append("busy"))
                self.assertEqual(caught.exception.code, "TARGET_LOCKS_BUSY")
            finally:
                mg.release_dual_locks(handles)

    def test_dl153_source_seal_never_overwrites_a_newer_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _ = write_state(tmp, "revoke_unfreezing", generation=7, schema=True)
            before = path.read_bytes()
            with self.assertRaises(mg.MigrateError) as caught:
                mg.seal_source_migrated_out(path)
            self.assertEqual(caught.exception.code, "SOURCE_NOT_MIGRATED_OUT")
            self.assertEqual(path.read_bytes(), before)
            source, _ = write_state(Path(tmp) / "source", "migrated-out", generation=6, schema=True)
            tx = mf.load_manifest(source)["authority_tx_id"]
            sealed = mg.seal_source_migrated_out(source)
            self.assertEqual(sealed["generation"], 6)
            self.assertEqual(mf.load_manifest(source)["authority_tx_id"], tx)

    def test_dl153_busy_locks_refuse_artifact_writers(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, authority = write_state(tmp, "committing")
            write_anchor(authority)
            handles = mg.acquire_dual_locks(authority, path)
            try:
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.resign_after_committing(path, authority, seed=SEED)
                self.assertEqual(caught.exception.code, "TARGET_LOCKS_BUSY")
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.write_pinned_images_override(authority, project="mega2", services={"mega2": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"})
                self.assertEqual(caught.exception.code, "TARGET_LOCKS_BUSY")
            finally:
                mg.release_dual_locks(handles)

    def test_dl153_grant_bound_seed_is_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, authority = write_state(tmp, "committing", target_prepare={
                "target_grant_key_sha256": "00" * 32,
            })
            write_anchor(authority)
            with self.assertRaises(mg.MigrateError) as caught:
                mg.resign_after_committing(path, authority, seed=SEED)
            self.assertEqual(caught.exception.code, "GRANT_KEY_INVALID")
            self.assertFalse((authority / ".mega2-authority.json").exists())

    def test_dl153_prepared_source_fingerprint_does_not_block_target_signer(self):
        with tempfile.TemporaryDirectory() as tmp:
            fingerprint = mg.grant_key_document(SEED)["source_grant_key_sha256"]
            path, authority = write_state(tmp, "committing", target_prepare={
                "source_grant_key_sha256": fingerprint,
            }, source_grant_key_sha256=fingerprint)
            write_anchor(authority)
            result = mg.resign_after_committing(path, authority, seed=SEED)
            self.assertTrue(result["anchor_unchanged"])
            self.assertTrue((authority / ".mega2-authority.json").is_file())
            written = json.loads((authority / ".mega2-authority.json").read_text(encoding="utf-8"))
            self.assertEqual(written["deployment_id"], "dep-tgt")

    def test_dl153_retry_re_signs_after_interrupted_publication(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, authority = write_state(tmp, "COMMITTED", generation=4, schema=True)
            with self.assertRaises(mg.MigrateError) as caught:
                mg.commit_cutover_committed(path, seed=SEED)
            self.assertEqual(caught.exception.code, "PROVENANCE_ANCHOR_MISSING")
            write_anchor(authority)
            result = mg.commit_cutover_committed(path, seed=SEED)
            self.assertTrue(result["reentry"])
            self.assertEqual(result["generation"], 5)
            self.assertEqual(result["bumped"], 0)
            self.assertTrue((authority / ".mega2-authority.json").is_file())
            written = json.loads((authority / ".mega2-authority.json").read_text(encoding="utf-8"))
            self.assertEqual(written["generation"], 5)

    def test_dl153_authority_root_conflict_preserves_existing_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, authority = write_state(tmp, "committing", schema=True)
            write_anchor(authority)
            destination = authority / ".mega2-authority.json"
            destination.write_text(json.dumps({
                "deployment_id": "dep-tgt", "project": "mega2",
                "authority_root": str(authority.parent / "other"),
            }), encoding="utf-8")
            before = destination.read_bytes()
            with self.assertRaises(mg.MigrateError) as caught:
                mg.resign_after_committing(path, authority, seed=SEED)
            self.assertEqual(caught.exception.code, "AUTHORITY_CONFLICT")
            self.assertEqual(destination.read_bytes(), before)

    def test_dl153_malformed_image_ids_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, authority = write_state(tmp, "committing")
            for bad in ("genedna/mega2", "sha256:abc\n    privileged: true", "repo:stable"):
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.write_pinned_images_override(authority, project="mega2", services={"mega2": bad})
                self.assertEqual(caught.exception.code, "PINNED_OVERRIDE_INVALID")
