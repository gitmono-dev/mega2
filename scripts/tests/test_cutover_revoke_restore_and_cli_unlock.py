"""Wave 5D Part 2: DL-94 revoke_unfreezing roll-forward and CLI unlock."""
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parents[1]
_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_SCRIPTS))
from deploy_local.py import app
from deploy_local.py import backup_restore as br
from deploy_local.py import manifest as mf
from deploy_local.py import migrator as mg


def secret_94():
    return {"target_id": "target-001", "target_challenge": "challenge-abc", "revoke_secret": "s3cret-94"}


def commit_94(secret):
    return mg.derive_revoke_commit(secret["target_id"], secret["target_challenge"], secret["revoke_secret"])


def receipt_94(**overrides):
    secret = secret_94()
    receipt = dict(secret)
    receipt["revoke_commit"] = commit_94(secret)
    receipt.update(overrides)
    return receipt


def service_tuple_94(name, image_id, *, was_running=True):
    return {
        "service": name,
        "existed": True,
        "cid": "cid-" + name,
        "image_ref": "mega2-" + name,
        "image_id": image_id,
        "repo_digests": ["registry/%s@sha256:aaa" % name],
        "rollback_tag": mg.freeze_rollback_tag("tx-94", name),
        "rendered_compose_sha256": hashlib.sha256(name.encode("utf-8")).hexdigest(),
        "was_running": was_running,
        "restart_policy": "unless-stopped" if was_running else "no",
        "max_retry_count": 0,
    }


def lock_state_94(*, originals=None, unrelated=True):
    originals = originals or {
        "mega2": ["mega2_app=c/postgres"],
        "views": ["=c/postgres"],
    }
    state = {
        "apply_order": ["mega2", "views"],
        "maintenance_db": "postgres",
        "roles": ["mega2_app"],
        "databases": {
            "mega2": {
                "public_connect": False,
                "role_connect": {"mega2_app": True},
                "orig_managed_db_acl": originals["mega2"],
                "orig_managed_db_settings": {},
            },
            "views": {
                "public_connect": True,
                "role_connect": {"mega2_app": True},
                "orig_managed_db_acl": originals["views"],
                "orig_managed_db_settings": {},
            },
        },
    }
    if unrelated:
        state["unrelated_db"] = "unrelated"
    return state


def pre_freeze_document_94(*, originals=None, renamed=None, sealed_modes=None, unrelated=True):
    services = {
        "mega2": service_tuple_94("mega2", "sha256:mega2-94", was_running=True),
        "megaui": service_tuple_94("megaui", "sha256:megaui-94", was_running=False),
    }
    document = {
        "schema": mg.FREEZE_STATE_SCHEMA,
        "tx_id": "tx-94",
        "project": "mega2",
        "created_at": "2026-12-17T00:00:00Z",
        "stage": "frozen",
        "freeze_seq": 2,
        "services": services,
        "absent_services": [],
        "external_pg_lock_state": lock_state_94(originals=originals, unrelated=unrelated),
        "mount_groups": {},
        "binds": [],
        "ports": {},
        "fstab": {},
        "systemd": {},
        "lvm": {},
        "freeze_manifest_sha256": hashlib.sha256(b"manifest").hexdigest(),
        "frozen": True,
        "rollback_tags": {name: snapshot["rollback_tag"] for name, snapshot in services.items()},
        "renamed": list(renamed or []),
    }
    if sealed_modes:
        document["sealed_modes"] = sealed_modes
    return document


def revoke_manifest_94(root, state="revoke_unfreezing", *, generation=5, consumed=None, tx_id="tx-94"):
    receipt = receipt_94()
    grant = {
        "source_deployment_id": "dep-0001",
        "source_generation": 3,
        "grant_tx_id": "grant-tx-1",
        "target_id": receipt["target_id"],
        "target_challenge": receipt["target_challenge"],
        "revoke_commit": receipt["revoke_commit"],
        "freeze_seq": 2,
        "final_snapshot_sha256": hashlib.sha256(b"snapshot").hexdigest(),
        "issued_at_utc": "2026-12-17T00:00:00Z",
        "expires_at_utc": "2026-12-17T01:00:00Z",
    }
    document = {
        "manifest_version": 1,
        "project": "mega2",
        "deployment_id": "dep-0001",
        "generation": generation,
        "challenge_state": state,
        "active_grant": grant,
        "freeze_intent": {"tx_id": tx_id, "freeze_seq": 2},
    }
    if state == "revoke_unfreezing":
        document["consumed_revoke_commit"] = receipt["revoke_commit"] if consumed is None else consumed
        document["revoke_unfreezing"] = {"tx_id": tx_id, "at": "2026-12-17T00:10:00Z"}
    path = Path(root) / "deployment-manifest.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)
    return path


class RevokePg:
    """Managed-database session that keeps CONNECT bits and can return NULL datacl."""

    def __init__(self, databases, originals):
        self.databases = {name: (None if acl is None else list(acl)) for name, acl in databases.items()}
        self.originals = dict(originals)
        self.autocommit = True
        self.queries = []
        self.executed = []

    def _mapping(self, datacl):
        if datacl is None:
            return {"": set("Tc")}
        mapping = {}
        for entry in datacl:
            grantee, _, rest = str(entry).partition("=")
            mapping[grantee] = set(rest.split("/")[0])
        return mapping

    def _render(self, mapping, original):
        if original is None and mapping.get("", set()) == set("Tc") and set(mapping) <= {""}:
            return None
        items = []
        for grantee, privileges in mapping.items():
            if not privileges:
                continue
            items.append("%s=%s/postgres" % (grantee, "".join(sorted(privileges))))
        return items

    def query(self, sql, params=()):
        self.queries.append((sql, tuple(params)))
        if "pg_terminate_backend" in sql:
            return [{"pg_terminate_backend": True}]
        if "FROM pg_stat_activity" in sql:
            return []
        if "SELECT datname, datacl FROM pg_database" in sql:
            names = params[0] if params and isinstance(params[0], (list, tuple)) else [params[0]]
            rows = []
            for name in names:
                if name in self.databases:
                    rows.append({"datname": name, "datacl": self.databases[name]})
            return rows
        if sql.startswith("SELECT 1 AS live"):
            return [{"live": 1}]
        return []

    def execute(self, sql, params=()):
        self.executed.append((sql, tuple(params)))
        parts = sql.split()
        if len(parts) < 7 or parts[3] != "DATABASE":
            return 1
        db = parts[4]
        grantee = "" if parts[6] == "PUBLIC" else parts[6]
        mapping = self._mapping(self.databases.get(db))
        privileges = mapping.setdefault(grantee, set())
        if parts[0] == "GRANT":
            privileges.add("c")
        elif parts[0] == "REVOKE":
            privileges.discard("c")
        self.databases[db] = self._render(mapping, self.originals.get(db))
        return 1


class UnrelatedPg:
    def __init__(self, database="unrelated"):
        self.database = database
        self.created = False
        self.temp_rows = []
        self.queries = []
        self.executed = []

    def query(self, sql, params=()):
        self.queries.append((sql, tuple(params)))
        if "current_database()" in sql:
            return [{"db": self.database}]
        if "pg_database WHERE datname = %s" in sql:
            return [{"datname": params[0]}] if params and params[0] == self.database else []
        if sql.startswith("SELECT 1 AS live"):
            return [{"live": 1}]
        if "SELECT token FROM mega2_freeze_live" in sql:
            return [{"token": token} for token in self.temp_rows]
        return []

    def execute(self, sql, params=()):
        self.executed.append((sql, tuple(params)))
        if "CREATE TEMP TABLE" in sql and "mega2_freeze_live" in sql:
            self.created = True
            return 1
        if "INSERT INTO mega2_freeze_live" in sql:
            self.temp_rows.append(params[0])
            return 1
        return 1


class RollbackDocker:
    def __init__(self, services, *, project="mega2"):
        self.services = services
        self.project = project
        self.calls = []
        self.tags = {}
        self.started = []
        self.removed = []
        self.containers = {}
        for name, snapshot in services.items():
            self.tags[snapshot["image_id"]] = snapshot["image_id"]
            self.tags[snapshot["rollback_tag"]] = snapshot["image_id"]

    def run(self, argv):
        argv = [str(part) for part in argv]
        self.calls.append(argv)
        if argv[:2] == ["image", "inspect"]:
            image = argv[2]
            if image in self.tags or image in {item["image_id"] for item in self.services.values()}:
                return 0, json.dumps([{"Id": image}]), ""
            return 1, "", "Error: No such image: %s" % image
        if argv[:2] == ["image", "rm"]:
            tag = argv[2]
            self.removed.append(tag)
            if tag not in self.tags:
                return 1, "", "Error: No such image: %s" % tag
            del self.tags[tag]
            return 0, "", ""
        if argv and argv[0] == "tag":
            self.tags[argv[2]] = argv[1]
            return 0, "", ""
        if argv and argv[0] == "compose" and "up" in argv:
            name = argv[-1]
            path = Path(argv[argv.index("-f") + 1])
            pinned = br.parse_rollback_compose(path.read_text(encoding="utf-8"))
            tag = pinned.get(name)
            image = self.services[name]["image_id"] if tag == self.services[name]["rollback_tag"] else tag
            cid = "%s-%s-1" % (self.project, name)
            self.containers[cid] = {
                "Id": cid,
                "Image": image,
                "HostConfig": {"RestartPolicy": {"Name": "no"}},
                "State": {"Running": False},
            }
            self.containers[name + "-compose"] = cid
            return 0, "", ""
        if argv and argv[0] == "compose" and "ps" in argv:
            name = argv[-1]
            cid = self.containers.get(name + "-compose")
            return (0, cid + "\n", "") if cid else (0, "", "")
        if argv and argv[0] == "inspect":
            target = argv[1]
            if target in self.containers and isinstance(self.containers[target], dict):
                return 0, json.dumps([self.containers[target]]), ""
            return 1, "", "no such container"
        if argv and argv[0] == "update":
            target = argv[-1]
            self.containers[target]["HostConfig"]["RestartPolicy"]["Name"] = argv[1].split("=", 1)[1]
            return 0, "", ""
        if argv and argv[0] == "start":
            target = argv[1]
            self.started.append(target)
            self.containers[target]["State"]["Running"] = True
            return 0, "", ""
        return 0, "", ""


class Host94:
    def run(self, argv):
        return 0, "", ""


def write_group(root, name, marker_names):
    frozen = Path(root) / ("frozen-" + name)
    frozen.mkdir()
    (frozen / "data.txt").write_text(name, encoding="utf-8")
    for marker in marker_names:
        (frozen / marker).write_text("owner", encoding="utf-8")
    return frozen, Path(root) / ("live-" + name)


def prepare_authority_94(root, *, originals=None, current=None, renamed=None, sealed_modes=None, unrelated=True):
    authority = Path(root) / "authority"
    authority.mkdir(mode=0o700)
    document = pre_freeze_document_94(
        originals=originals, renamed=renamed, sealed_modes=sealed_modes, unrelated=unrelated,
    )
    mg.write_pre_freeze_state(authority, document)
    mg.write_freeze_rollback_compose(authority, document["services"], "tx-94")
    originals = originals or {
        "mega2": ["mega2_app=c/postgres"],
        "views": ["=c/postgres"],
    }
    current = current or {
        "mega2": ["mega2_app=c/postgres"],
        "views": ["mega2_app=c/postgres"],
    }
    return authority, document, originals, current


class D94RevokeResumeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.authority, self.freeze_doc, self.originals, self.current = prepare_authority_94(self.root)
        self.lock_path = self.root / "host.lock"

    def tearDown(self):
        self.tmp.cleanup()

    def drivers(self, manifest, *, pg=None, docker=None, unrelated=True):
        payload = {
            "manifest_path": manifest,
            "authority_root": self.authority,
            "tx_id": "tx-94",
            "docker": docker or RollbackDocker(self.freeze_doc["services"]),
            "pg": pg or RevokePg(self.current, self.originals),
            "host": Host94(),
            "system": "Linux",
            "managed_roles": ("mega2_app",),
            "maintenance_db": "postgres",
            "project": "mega2",
            "dir_sync": lambda _directory: None,
            "fsync_dir": lambda _directory: None,
            "host_lock_path": str(self.lock_path),
        }
        if unrelated:
            payload["unrelated_db"] = "unrelated"
            payload["unrelated_pg"] = UnrelatedPg()
        return payload

    def test_dl94_revoke_unfreezing_resume_completes_without_second_bump(self):
        manifest = revoke_manifest_94(self.authority, "revoke_unfreezing", generation=5)
        result = mg.complete_revoke_unfreezing(receipt=receipt_94(), **self.drivers(manifest))
        self.assertTrue(result["resumed"])
        self.assertEqual(result["generation"], 5)
        self.assertFalse(result["bumped"])
        self.assertEqual(result["challenge_state"], "clean")
        self.assertEqual(result["steps"]["pg_preimage_residue"]["residue"], 0)
        self.assertEqual(result["steps"]["rebuild_residue"]["residue"], 0)
        self.assertEqual(result["steps"]["residue"]["total"], 0)
        self.assertTrue(result["steps"]["clean_authority"])
        on_disk = mf.load_manifest(manifest)
        self.assertEqual(on_disk["generation"], 5)
        self.assertEqual(on_disk["challenge_state"], "clean")
        self.assertIsNone(on_disk["active_grant"])
        self.assertFalse(mg.freeze_state_path(self.authority).exists())
        self.assertFalse(br.rollback_compose_path(self.authority, "tx-94").exists())
        info = mf.inspect_local_write_authority(
            manifest, "deploy", read_only=True, authority_root=self.authority,
        )
        self.assertTrue(info["allowed"])

    def test_dl94_resume_with_foreign_receipt_fails_closed(self):
        manifest = revoke_manifest_94(self.authority, "revoke_unfreezing", generation=5)
        before = manifest.read_text(encoding="utf-8")
        foreign = receipt_94(revoke_secret="another-secret")
        foreign["revoke_commit"] = commit_94(foreign)
        with self.assertRaises(mg.MigrateError) as caught:
            mg.complete_revoke_unfreezing(receipt=foreign, **self.drivers(manifest))
        self.assertIn(caught.exception.code, ("AUTHORITY_STATE_BLOCKED", "REVOKE_RECEIPT_MISMATCH"))
        self.assertEqual(manifest.read_text(encoding="utf-8"), before)
        self.assertEqual(mf.current_generation(mf.load_manifest(manifest)), 5)
        self.assertTrue(mg.freeze_state_path(self.authority).exists())

    def test_dl94_migrated_out_advance_bumps_once_and_resume_is_idempotent(self):
        manifest = revoke_manifest_94(self.authority, "migrated-out", generation=4)
        result = mg.complete_revoke_unfreezing(receipt=receipt_94(), **self.drivers(manifest))
        self.assertFalse(result["resumed"])
        self.assertEqual(result["generation"], 5)
        self.assertEqual(mf.current_generation(mf.load_manifest(manifest)), 5)
        self.assertEqual(mf.load_manifest(manifest)["challenge_state"], "clean")
        with self.assertRaises(mg.MigrateError) as again:
            mg.complete_revoke_unfreezing(receipt=receipt_94(), **self.drivers(manifest))
        self.assertEqual(again.exception.code, "AUTHORITY_STATE_BLOCKED")
        self.assertEqual(mf.load_manifest(manifest)["generation"], 5)

    def test_dl94_crash_after_reverse_rename_resumes(self):
        first, first_src = write_group(self.root, "one", [".mega2-owner-mega2"])
        renamed = [{"src": str(first_src), "frozen": str(first), "owner_markers": [".mega2-owner-mega2"]}]
        seal = mg.seal_frozen_groups(renamed)
        document = pre_freeze_document_94(renamed=renamed)
        mg.bind_sealed_modes(document, seal)
        mg.write_pre_freeze_state(self.authority, document)
        self.freeze_doc = document
        manifest = revoke_manifest_94(self.authority, "revoke_unfreezing", generation=5)
        original = mg.return_external_pg_after_revoke

        def boom(*_args, **_kwargs):
            raise mg.MigrateError("EXTERNAL_PG_UNREACHABLE", "injected crash after rename")

        mg.return_external_pg_after_revoke = boom
        try:
            with self.assertRaises(mg.MigrateError) as crashed:
                mg.complete_revoke_unfreezing(receipt=receipt_94(), **self.drivers(manifest))
            self.assertEqual(crashed.exception.code, "EXTERNAL_PG_UNREACHABLE")
        finally:
            mg.return_external_pg_after_revoke = original
        self.assertFalse(first.exists())
        self.assertTrue(first_src.is_dir())
        self.assertEqual(mf.load_manifest(manifest)["challenge_state"], "revoke_unfreezing")
        self.assertEqual(mf.load_manifest(manifest)["generation"], 5)
        result = mg.complete_revoke_unfreezing(receipt=receipt_94(), **self.drivers(manifest))
        self.assertTrue(result["resumed"])
        self.assertEqual(result["generation"], 5)
        self.assertTrue(first_src.is_dir())
        self.assertEqual(result["steps"]["posix"]["rename"]["restored"][0]["resumed"], True)
        self.assertEqual(mf.load_manifest(manifest)["challenge_state"], "clean")

    def test_dl94_crash_during_cleanup_resumes_from_journal(self):
        manifest = revoke_manifest_94(self.authority, "revoke_unfreezing", generation=5)
        original = mg.cleanup_revoke_residue

        def partial(docker, authority_root, document, tx_id, *, journal=None):
            compose = br.rollback_compose_path(authority_root, tx_id)
            if compose.exists():
                compose.unlink()
            raise mg.MigrateError("UNFREEZE_RESIDUE", "injected crash during cleanup")

        mg.cleanup_revoke_residue = partial
        try:
            with self.assertRaises(mg.MigrateError) as crashed:
                mg.complete_revoke_unfreezing(receipt=receipt_94(), **self.drivers(manifest))
            self.assertEqual(crashed.exception.code, "UNFREEZE_RESIDUE")
        finally:
            mg.cleanup_revoke_residue = original
        self.assertTrue(mg.revoke_cleanup_journal_path(self.authority, "tx-94").is_file())
        self.assertTrue(mg.freeze_state_path(self.authority).exists())
        self.assertFalse(br.rollback_compose_path(self.authority, "tx-94").exists())
        self.assertEqual(mf.load_manifest(manifest)["challenge_state"], "revoke_unfreezing")
        result = mg.complete_revoke_unfreezing(receipt=receipt_94(), **self.drivers(manifest))
        self.assertTrue(result["steps"]["cleanup_resumed"])
        self.assertEqual(result["generation"], 5)
        self.assertEqual(mf.load_manifest(manifest)["challenge_state"], "clean")
        self.assertFalse(mg.freeze_state_path(self.authority).exists())
        self.assertFalse(mg.revoke_cleanup_journal_path(self.authority, "tx-94").exists())

    def test_dl94_foreign_transaction_is_refused_before_restore(self):
        manifest = revoke_manifest_94(self.authority, "revoke_unfreezing", generation=5, tx_id="tx-other")
        before = manifest.read_text(encoding="utf-8")
        with self.assertRaises(mg.MigrateError) as caught:
            mg.complete_revoke_unfreezing(receipt=receipt_94(), **self.drivers(manifest))
        self.assertEqual(caught.exception.code, "AUTHORITY_STATE_BLOCKED")
        self.assertEqual(manifest.read_text(encoding="utf-8"), before)
        self.assertTrue(mg.freeze_state_path(self.authority).exists())
        self.assertTrue(br.rollback_compose_path(self.authority, "tx-94").exists())

    def test_dl94_null_and_reordered_datacl_are_not_false_residue(self):
        self.assertTrue(mg.datacl_privileges_match(None, ["=Tc/postgres"]))
        self.assertTrue(mg.datacl_privileges_match(
            ["mega2_app=c/postgres", "=c/postgres"],
            ["=c/postgres", "mega2_app=c/postgres"],
        ))
        originals = {"mega2": None, "views": ["=c/postgres", "mega2_app=c/postgres"]}
        current = {"mega2": ["=T/postgres"], "views": ["mega2_app=c/postgres"]}
        self.tmp.cleanup()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.lock_path = self.root / "host.lock"
        self.authority, self.freeze_doc, self.originals, self.current = prepare_authority_94(
            self.root, originals=originals, current=current,
        )
        pg = RevokePg(current, originals)
        residue_before = mg.external_pg_preimage_residue(pg, self.freeze_doc, maintenance_db="postgres")
        self.assertEqual(residue_before["residue"], 2)
        manifest = revoke_manifest_94(self.authority, "revoke_unfreezing", generation=5)
        result = mg.complete_revoke_unfreezing(receipt=receipt_94(), **self.drivers(manifest, pg=pg))
        self.assertEqual(result["steps"]["pg_preimage_residue"]["residue"], 0)
        self.assertTrue(mg.datacl_privileges_match(pg.databases["mega2"], None))
        self.assertTrue(mg.datacl_privileges_match(
            pg.databases["views"], ["mega2_app=c/postgres", "=c/postgres"],
        ))
        self.assertEqual(result["generation"], 5)

    def test_dl94_pg_and_rebuild_residue_counters_reach_zero(self):
        docker = RollbackDocker(self.freeze_doc["services"])
        pg = RevokePg(self.current, self.originals)
        before_pg = mg.external_pg_preimage_residue(pg, self.freeze_doc, maintenance_db="postgres")
        before_rebuild = mg.rebuilt_container_residue(
            docker, self.freeze_doc, authority_root=self.authority, tx_id="tx-94",
        )
        self.assertGreater(before_pg["residue"] + before_rebuild["residue"], 0)
        manifest = revoke_manifest_94(self.authority, "revoke_unfreezing", generation=5)
        result = mg.complete_revoke_unfreezing(
            receipt=receipt_94(), **self.drivers(manifest, pg=pg, docker=docker),
        )
        self.assertEqual(
            result["steps"]["pg_preimage_residue"]["residue"] + result["steps"]["rebuild_residue"]["residue"],
            0,
        )
        after = mg.revoke_fence_residue(self.authority, self.freeze_doc, "tx-94")
        self.assertEqual(after["total"], 0)

    def test_dl94_missing_and_unreadable_receipts(self):
        out = io.StringIO()
        err = io.StringIO()
        code = mg.migrate_cli(["unfreeze", "--revoke-receipt", "/nonexistent"], out=out, err=err)
        self.assertEqual(code, 2)
        self.assertIn("REVOKE_RECEIPT_REQUIRED", err.getvalue())
        self.assertNotIn("MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED", err.getvalue())
        bad = self.root / "bad-receipt.json"
        bad.write_text("not-json", encoding="utf-8")
        err_bad = io.StringIO()
        self.assertEqual(mg.migrate_cli(["unfreeze", "--revoke-receipt", str(bad)], out=out, err=err_bad), 2)
        self.assertIn("REVOKE_RECEIPT_INVALID", err_bad.getvalue())
        self.assertNotIn("MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED", err_bad.getvalue())

    def test_dl94_cli_runs_a_valid_receipt_with_drivers(self):
        manifest = revoke_manifest_94(self.authority, "revoke_unfreezing", generation=5)
        receipt_path = self.root / "receipt.json"
        receipt_path.write_text(json.dumps(receipt_94()), encoding="utf-8")
        out = io.StringIO()
        err = io.StringIO()
        code = mg.migrate_cli(
            ["unfreeze", "--revoke-receipt", str(receipt_path)],
            out=out,
            err=err,
            drivers=self.drivers(manifest),
        )
        self.assertEqual(code, 0, err.getvalue())
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["generation"], 5)
        self.assertEqual(payload["challenge_state"], "clean")
        self.assertNotIn("migrate show-grant-pubkey", mg.DEFAULT_DISPATCH)
        self.assertIs(mg.MIGRATE_REVOKE_RECEIPT_CLI_OPEN, True)
        self.assertEqual(app._parse_lifecycle(["migrate", "unfreeze", "--revoke-receipt", str(receipt_path)]), (None, None))

    def test_dl94_bundled_entry_requires_receipt_and_completes_with_fakes(self):
        script = _ROOT / "deploy-local.sh"
        missing = subprocess.run(
            [str(script), "--non-interactive", "migrate", "unfreeze", "--revoke-receipt", "/nonexistent"],
            cwd=str(_ROOT),
            capture_output=True,
            text=True,
            env={**os.environ, "HOME": str(self.root / "home"), "MEGA2_DEPLOY_DIR": str(self.root / "state")},
        )
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("REVOKE_RECEIPT_REQUIRED", missing.stdout + missing.stderr)
        self.assertNotIn("MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED", missing.stdout + missing.stderr)

        bad = self.root / "unreadable.json"
        bad.write_text("{", encoding="utf-8")
        unreadable = subprocess.run(
            [str(script), "--non-interactive", "migrate", "unfreeze", "--revoke-receipt", str(bad)],
            cwd=str(_ROOT),
            capture_output=True,
            text=True,
            env={**os.environ, "HOME": str(self.root / "home"), "MEGA2_DEPLOY_DIR": str(self.root / "state")},
        )
        self.assertNotEqual(unreadable.returncode, 0)
        self.assertIn("REVOKE_RECEIPT_INVALID", unreadable.stdout + unreadable.stderr)

        deploy_dir = self.root / "live-state"
        authority = deploy_dir / "secrets" / "mega2"
        authority.mkdir(parents=True, mode=0o700)
        document = pre_freeze_document_94(unrelated=False)
        mg.write_pre_freeze_state(authority, document)
        mg.write_freeze_rollback_compose(authority, document["services"], "tx-94")
        revoke_manifest_94(authority, "revoke_unfreezing", generation=5)
        receipt_path = self.root / "live-receipt.json"
        receipt_path.write_text(json.dumps(receipt_94()), encoding="utf-8")
        bindir = self.root / "bin"
        bindir.mkdir()
        state_path = self.root / "fake-state.json"
        state_path.write_text(json.dumps({
            "services": document["services"],
            "databases": {
                "mega2": ["mega2_app=c/postgres"],
                "views": ["mega2_app=c/postgres"],
            },
            "originals": {
                "mega2": ["mega2_app=c/postgres"],
                "views": ["=c/postgres"],
            },
            "containers": {},
            "tags": {
                "sha256:mega2-94": "sha256:mega2-94",
                "sha256:megaui-94": "sha256:megaui-94",
                document["services"]["mega2"]["rollback_tag"]: "sha256:mega2-94",
                document["services"]["megaui"]["rollback_tag"]: "sha256:megaui-94",
            },
        }), encoding="utf-8")
        docker = bindir / "docker"
        docker.write_text(_FAKE_DOCKER, encoding="utf-8")
        os.chmod(docker, 0o755)
        psql = bindir / "psql"
        psql.write_text(_FAKE_PSQL, encoding="utf-8")
        os.chmod(psql, 0o755)
        env = {
            **os.environ,
            "HOME": str(self.root / "home"),
            "MEGA2_DEPLOY_DIR": str(deploy_dir),
            "MEGA2_PG_DSN": "postgresql://mega2@localhost/postgres",
            "MEGA2_FAKE_STATE": str(state_path),
            "PATH": str(bindir) + os.pathsep + os.environ.get("PATH", ""),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        completed = subprocess.run(
            [str(script), "--non-interactive", "migrate", "unfreeze", "--revoke-receipt", str(receipt_path)],
            cwd=str(_ROOT),
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        payload = json.loads(completed.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["challenge_state"], "clean")
        self.assertEqual(payload["generation"], 5)
        self.assertFalse((authority / "pre_freeze_state.json").exists())
        self.assertFalse((authority / "rollback-compose-tx-94.yml").exists())
        self.assertNotIn("MIGRATE_DRIVERS_REQUIRED", completed.stdout + completed.stderr)


_FAKE_DOCKER = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
state_path = Path(os.environ["MEGA2_FAKE_STATE"])
state = json.loads(state_path.read_text(encoding="utf-8"))
argv = sys.argv[1:]

def save():
    state_path.write_text(json.dumps(state), encoding="utf-8")

if argv[:2] == ["image", "inspect"]:
    image = argv[2]
    if image in state["tags"] or image in {item["image_id"] for item in state["services"].values()}:
        print(json.dumps([{"Id": image}]))
        raise SystemExit(0)
    sys.stderr.write("Error: No such image: %s\n" % image)
    raise SystemExit(1)
if argv[:2] == ["image", "rm"]:
    tag = argv[2]
    if tag not in state["tags"]:
        sys.stderr.write("Error: No such image: %s\n" % tag)
        raise SystemExit(1)
    del state["tags"][tag]
    save()
    raise SystemExit(0)
if argv and argv[0] == "tag":
    state["tags"][argv[2]] = argv[1]
    save()
    raise SystemExit(0)
if argv and argv[0] == "compose" and "up" in argv:
    name = argv[-1]
    path = Path(argv[argv.index("-f") + 1])
    image = None
    current = None
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("  ") and not line.startswith("    ") and line.rstrip().endswith(":"):
            current = line.strip()[:-1]
        elif line.startswith("    image:") and current == name:
            image = line.split(":", 1)[1].strip()
    snapshot = state["services"][name]
    resolved = snapshot["image_id"] if image == snapshot["rollback_tag"] else image
    cid = "mega2-%s-1" % name
    state["containers"][cid] = {"Id": cid, "Image": resolved, "HostConfig": {"RestartPolicy": {"Name": "no"}}, "State": {"Running": False}}
    state["containers"][name + "-compose"] = cid
    save()
    raise SystemExit(0)
if argv and argv[0] == "compose" and "ps" in argv:
    cid = state["containers"].get(argv[-1] + "-compose")
    if cid:
        print(cid)
    raise SystemExit(0)
if argv and argv[0] == "inspect":
    target = argv[1]
    payload = state["containers"].get(target)
    if isinstance(payload, dict) and "Image" in payload:
        print(json.dumps([payload]))
        raise SystemExit(0)
    sys.stderr.write("no such container\n")
    raise SystemExit(1)
if argv and argv[0] == "update":
    target = argv[-1]
    state["containers"][target]["HostConfig"]["RestartPolicy"]["Name"] = argv[1].split("=", 1)[1]
    save()
    raise SystemExit(0)
if argv and argv[0] == "start":
    state["containers"][argv[1]]["State"]["Running"] = True
    save()
    raise SystemExit(0)
raise SystemExit(0)
'''

_FAKE_PSQL = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
state_path = Path(os.environ["MEGA2_FAKE_STATE"])
state = json.loads(state_path.read_text(encoding="utf-8"))
sql = ""
args = sys.argv[1:]
if "-c" in args:
    sql = args[args.index("-c") + 1]
inner = sql
prefix = "SELECT COALESCE(json_agg(row_to_json(q)), '[]'::json) FROM ("
if sql.startswith(prefix) and sql.endswith(") q"):
    inner = sql[len(prefix):-3]

def mapping(datacl):
    if datacl is None:
        return {"": set("Tc")}
    result = {}
    for entry in datacl:
        grantee, _, rest = str(entry).partition("=")
        result[grantee] = set(rest.split("/")[0])
    return result

def render(values, original):
    if original is None and values.get("", set()) == set("Tc") and set(values) <= {""}:
        return None
    items = []
    for grantee, privileges in values.items():
        if privileges:
            items.append("%s=%s/postgres" % (grantee, "".join(sorted(privileges))))
    return items

def save():
    state_path.write_text(json.dumps(state), encoding="utf-8")

if inner.startswith("SELECT") or inner.startswith("select"):
    rows = []
    if "pg_terminate_backend" in inner:
        rows = [{"pg_terminate_backend": True}]
    elif "FROM pg_stat_activity" in inner:
        rows = []
    elif "SELECT datname, datacl FROM pg_database" in inner:
        for name, datacl in state["databases"].items():
            if ("'%s'" % name) in inner or name in inner:
                rows.append({"datname": name, "datacl": datacl})
    elif inner.startswith("SELECT 1 AS live"):
        rows = [{"live": 1}]
    print(json.dumps(rows))
    raise SystemExit(0)

parts = inner.split()
if len(parts) >= 7 and parts[3] == "DATABASE":
    db = parts[4]
    grantee = "" if parts[6] == "PUBLIC" else parts[6]
    values = mapping(state["databases"].get(db))
    privileges = values.setdefault(grantee, set())
    if parts[0] == "GRANT":
        privileges.add("c")
    elif parts[0] == "REVOKE":
        privileges.discard("c")
    state["databases"][db] = render(values, state["originals"].get(db))
    save()
raise SystemExit(0)
'''


if __name__ == "__main__":
    unittest.main()
