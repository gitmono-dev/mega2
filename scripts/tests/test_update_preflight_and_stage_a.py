"""DL-21: update preflight before any adoption write."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from deploy_local.py import manifest as mf
from deploy_local.py import updater
import dl21_world as world


def write_manifest(root, **overrides):
    document = {
        "schema_version": 1,
        "deployment_id": "dep-fixture",
        "project": "mega2",
        "authority_root": str(Path(root)),
        "manifest_version": 1,
        "generation": 3,
        "authority_tx_id": 0,
        "challenge_state": "clean",
        "active_grant": None,
        "pinned_images": {},
    }
    document.update(overrides)
    path = Path(root) / "deployment-manifest.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def ready_world(root, **manifest_overrides):
    path = write_manifest(root, **manifest_overrides)
    spec, docker, pg = world.open_world()
    docker.seed_v1_anchors(
        spec["project"],
        manifest_overrides.get("deployment_id", "dep-fixture"),
        str(Path(root)),
    )
    return path, spec, docker, pg


def mutating_calls(docker):
    return updater.mutating_docker_calls(docker)


def lock_runs(docker):
    found = []
    for call in docker.calls:
        if call and call[0] == "run" and "--name" in call:
            name = call[call.index("--name") + 1]
            if str(name).startswith("mega2-lock-"):
                found.append(call)
    return found


class RunOnlyDocker:
    """Docker CLI double with ``run`` and no ``tags`` attribute."""

    def __init__(self, inner):
        self._inner = inner
        self.calls = inner.calls

    def run(self, *args):
        return self._inner.run(*args)


class Dl21Tests(unittest.TestCase):
    def test_dl21_fenced_manifest_blocks_before_write(self):
        for state in ("fenced", "locked", "revoked", "disabled"):
            with tempfile.TemporaryDirectory() as root:
                path, spec, docker, pg = ready_world(root, challenge_state=state)
                before = path.read_bytes()
                with self.assertRaises(updater.UpdateError) as caught:
                    updater.precheck_foundations(spec, root, docker, pg)
                self.assertEqual(caught.exception.code, "WRITE_AUTHORITY_FENCED")
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(pg.queries, [])
                self.assertEqual(mutating_calls(docker), [])
                self.assertTrue(any(call and call[0] == "inspect" for call in docker.calls))

    def test_dl21_residual_fence_reports_without_writes(self):
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            (Path(root) / "backup-fence-state.json").write_text("{}\n", encoding="utf-8")
            before = world.file_snapshot(root)
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "RESIDUAL_FENCE_STATE")
            self.assertEqual(world.file_snapshot(root), before)
            self.assertEqual(pg.queries, [])
            self.assertEqual(docker.calls, [])
            self.assertEqual(path.read_bytes(), before["deployment-manifest.json"])

    def test_dl21_migrator_url_is_syntax_only(self):
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            spec["external_mega2_migrator_url"] = (
                "postgresql://migrator_ext@db.internal:5432/mega_migrate"
            )
            pg.role_oids["migrator_ext"] = 21
            before = path.read_bytes()
            result = updater.precheck_foundations(spec, root, docker, pg, dry_run=True)
            self.assertTrue(result["dry_run"])
            self.assertFalse(result["committed"])
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(pg.migrator_probes, [spec["external_mega2_migrator_url"]])
            self.assertTrue(updater.validate_migrator_url(spec["external_mega2_migrator_url"]))
        for bad in (
            "https://migrator.internal/job",
            "postgresql://u:p@h:notaport/db",
            "postgresql://?",
            "postgresql://@/",
            "postgresql://[::1/db",
            "postgresql://migrator@db.internal:5432/mega\n",
            "not a url",
        ):
            with self.assertRaises(updater.UpdateError) as caught:
                updater.validate_migrator_url(bad)
            self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            spec["external_mega2_migrator_url"] = "https://migrator.internal/job"
            before = path.read_bytes()
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
            self.assertEqual(path.read_bytes(), before)
            self.assertNotIn("adopted_ops", path.read_text(encoding="utf-8"))

    def test_dl21_pre_backup_flag_rejected_before_disk(self):
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            before = path.read_bytes()
            touched = []
            root_text = str(Path(root))
            real_read_bytes = Path.read_bytes
            real_read_text = Path.read_text
            real_exists = Path.exists
            real_is_dir = Path.is_dir
            real_is_file = Path.is_file
            real_glob = Path.glob
            real_iterdir = Path.iterdir
            real_listdir = os.listdir
            real_open = os.open

            def under_root(target):
                text = str(target)
                return text == root_text or text.startswith(root_text + os.sep)

            def spy_read_bytes(self, *args, **kwargs):
                if under_root(self):
                    touched.append(("read_bytes", str(self)))
                return real_read_bytes(self, *args, **kwargs)

            def spy_read_text(self, *args, **kwargs):
                if under_root(self):
                    touched.append(("read_text", str(self)))
                return real_read_text(self, *args, **kwargs)

            def spy_exists(self, *args, **kwargs):
                if under_root(self):
                    touched.append(("exists", str(self)))
                return real_exists(self, *args, **kwargs)

            def spy_is_dir(self, *args, **kwargs):
                if under_root(self):
                    touched.append(("is_dir", str(self)))
                return real_is_dir(self, *args, **kwargs)

            def spy_is_file(self, *args, **kwargs):
                if under_root(self):
                    touched.append(("is_file", str(self)))
                return real_is_file(self, *args, **kwargs)

            def spy_glob(self, *args, **kwargs):
                if under_root(self):
                    touched.append(("glob", str(self)))
                return real_glob(self, *args, **kwargs)

            def spy_iterdir(self, *args, **kwargs):
                if under_root(self):
                    touched.append(("iterdir", str(self)))
                return real_iterdir(self, *args, **kwargs)

            def spy_listdir(path=".", *args, **kwargs):
                if under_root(path):
                    touched.append(("listdir", str(path)))
                return real_listdir(path, *args, **kwargs)

            def spy_open(path, *args, **kwargs):
                if under_root(path):
                    touched.append(("open", str(path)))
                return real_open(path, *args, **kwargs)

            with mock.patch.object(Path, "read_bytes", spy_read_bytes), \
                    mock.patch.object(Path, "read_text", spy_read_text), \
                    mock.patch.object(Path, "exists", spy_exists), \
                    mock.patch.object(Path, "is_dir", spy_is_dir), \
                    mock.patch.object(Path, "is_file", spy_is_file), \
                    mock.patch.object(Path, "glob", spy_glob), \
                    mock.patch.object(Path, "iterdir", spy_iterdir), \
                    mock.patch.object(os, "listdir", spy_listdir), \
                    mock.patch.object(os, "open", spy_open):
                for flag in ("--skip-pre-backup", "--skip-pre-backup=true"):
                    with self.assertRaises(updater.UpdateError) as caught:
                        updater.precheck_foundations(spec, root, docker, pg, argv=[flag])
                    self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
            self.assertEqual(touched, [])
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(pg.queries, [])
            self.assertEqual(docker.calls, [])
            self.assertEqual(list(Path(root).glob("*compose*")), [])

    def test_dl21_control_role_must_not_be_superuser(self):
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            before = path.read_bytes()
            pg.rolsuper = True
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "CONTROL_ROLE_IS_SUPERUSER")
            self.assertEqual(path.read_bytes(), before)
            self.assertNotIn("adopted_ops", path.read_text(encoding="utf-8"))
            self.assertTrue(any("pg_catalog.pg_roles" in sql and "rolsuper" in sql for sql, _ in pg.queries))
            self.assertFalse(any("pg_authid" in sql for sql, _ in pg.queries))

    def test_dl21_managed_roles_must_not_land_on_database_b(self):
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            before = path.read_bytes()
            pg.foreign_roles = True
            pg.b_connect = True
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "MANAGED_ROLE_ON_FOREIGN_DB")
            self.assertEqual(path.read_bytes(), before)
            self.assertNotIn("update", path.read_text(encoding="utf-8"))
            member_queries = [(sql, params) for sql, params in pg.queries if "pg_auth_members" in sql]
            self.assertTrue(member_queries)
            self.assertTrue(any("AS parent" in sql for sql, _params in member_queries))

    def test_dl21_adoption_commits_only_after_precheck(self):
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            before = path.read_bytes()
            pg.rolsuper = True
            with self.assertRaises(updater.UpdateError):
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(path.read_bytes(), before)
            pg.rolsuper = False
            result = updater.precheck_foundations(spec, root, docker, pg)
            self.assertTrue(result["committed"])
            self.assertIn("update", result["adopted_ops"])
            self.assertEqual(result["document"]["authority_state"], "v1_ready")
            self.assertGreater(result["document"]["adoption_docker_calls"], 0)
            self.assertEqual(result["write_locks"], len(lock_runs(docker)))
            self.assertGreaterEqual(result["write_locks"], 1)
            self.assertTrue(any(call and call[0] == "inspect" and "mega2-auth-mega2" in call for call in docker.calls))
            self.assertNotIn("mega2-lock-mega2", docker.authority)

    def test_dl21_dry_run_takes_no_write_lock_and_writes_no_compose(self):
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            before = path.read_bytes()
            result = updater.precheck_foundations(spec, root, docker, pg, dry_run=True)
            self.assertEqual(result["write_locks"], 0)
            self.assertEqual(lock_runs(docker), [])
            self.assertFalse(result["committed"])
            self.assertEqual(result["compose"], [])
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(list(Path(root).glob("*compose*")), [])
            self.assertEqual(mutating_calls(docker), [])

    def test_dl21_missing_pg_or_catalog_rows_refuse_commit(self):
        cases = (
            ("none", None),
            ("empty", "empty_rows"),
            ("malformed", "malformed_rows"),
        )
        for _name, flag in cases:
            with tempfile.TemporaryDirectory() as root:
                path, spec, docker, pg = ready_world(root)
                before = path.read_bytes()
                adapter = None if flag is None else pg
                if flag:
                    setattr(pg, flag, True)
                with self.assertRaises(updater.UpdateError) as caught:
                    updater.precheck_foundations(spec, root, docker, adapter)
                self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_UNPROVABLE")
                self.assertEqual(path.read_bytes(), before)
                self.assertNotIn("adopted_ops", path.read_text(encoding="utf-8"))

    def test_dl21_dict_rows_and_direct_connect_are_required(self):
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            before = path.read_bytes()
            pg.dict_rows = True
            result = updater.precheck_foundations(spec, root, docker, pg, dry_run=True)
            self.assertTrue(result["dry_run"])
            self.assertEqual(path.read_bytes(), before)
        for flag in ("public_connect", "inherited_connect"):
            with tempfile.TemporaryDirectory() as root:
                path, spec, docker, pg = ready_world(root)
                before = path.read_bytes()
                setattr(pg, flag, True)
                if flag == "public_connect":
                    pg.direct_connect = False
                with self.assertRaises(updater.UpdateError) as caught:
                    updater.precheck_foundations(spec, root, docker, pg)
                self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_UNPROVABLE")
                self.assertEqual(path.read_bytes(), before)

    def test_dl21_database_b_membership_and_sessions_are_independent(self):
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            before = path.read_bytes()
            pg.foreign_sessions = True
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "MANAGED_ROLE_ON_FOREIGN_DB")
            self.assertEqual(path.read_bytes(), before)
            self.assertTrue(any("pg_stat_activity" in sql for sql, _ in pg.queries))
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            before = path.read_bytes()
            pg.b_connect = True
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "MANAGED_ROLE_ON_FOREIGN_DB")
            self.assertEqual(path.read_bytes(), before)

    def test_dl21_migrator_overlap_cycle_and_unreachable_refuse(self):
        cases = (
            "postgresql://mega_app@db.internal:5432/mega?application_name=migrator",
            "postgresql://migrator@db.internal:5432/mega?application_name=other",
            "postgresql://mega_admin@db.internal:5432/postgres?x=1",
        )
        for url in cases:
            with tempfile.TemporaryDirectory() as root:
                path, spec, docker, pg = ready_world(root)
                spec["external_mega2_migrator_url"] = url
                before = path.read_bytes()
                with self.assertRaises(updater.UpdateError) as caught:
                    updater.precheck_foundations(spec, root, docker, pg)
                self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
                self.assertEqual(path.read_bytes(), before)
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            spec["external_mega2_migrator_url"] = "postgresql://migrator_ext@db.internal:5432/mega_migrate"
            pg.role_oids["migrator_ext"] = 21
            pg.unreachable = True
            before = path.read_bytes()
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
            self.assertEqual(path.read_bytes(), before)

    def test_dl21_real_docker_client_has_no_tags_and_scans_project_tags(self):
        client = mf.DockerClient()
        self.assertFalse(hasattr(client, "tags"))
        with tempfile.TemporaryDirectory() as root:
            path, spec, inner, pg = ready_world(root)
            docker = RunOnlyDocker(inner)
            inner.tags["mega2-rollback/other/mega2:1"] = spec["old_image_id"]
            result = updater.precheck_foundations(spec, root, docker, pg, dry_run=True)
            self.assertTrue(result["dry_run"])
            inner.tags["mega2-rollback/mega2/mega2:1"] = spec["old_image_id"]
            before = path.read_bytes()
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "RESIDUAL_FENCE_STATE")
            self.assertEqual(path.read_bytes(), before)

    def test_dl21_missing_anchors_refuse_before_adoption(self):
        with tempfile.TemporaryDirectory() as root:
            path = write_manifest(root)
            spec, docker, pg = world.open_world()
            before = path.read_bytes()
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "AUTHORITY_CONFLICT")
            self.assertEqual(path.read_bytes(), before)
            self.assertNotIn("adopted_ops", path.read_text(encoding="utf-8"))

    def test_dl21_legacy_adoption_creates_anchors_after_precheck(self):
        with tempfile.TemporaryDirectory() as root:
            spec, docker, pg = world.open_world()
            self.assertFalse((Path(root) / "deployment-manifest.json").exists())
            result = updater.precheck_foundations(spec, root, docker, pg)
            self.assertTrue(result["committed"])
            self.assertIn("update", result["adopted_ops"])
            self.assertTrue((Path(root) / "deployment-manifest.json").is_file())
            self.assertIn("mega2-auth-mega2", docker.authority)
            self.assertIn("mega2-auth-mega2", docker.volumes)
            self.assertGreater(result["adoption_docker_calls"], 0)
            self.assertGreaterEqual(result["write_locks"], 1)
            self.assertFalse((Path(root) / ".claim-intent.json").exists())

    def test_dl21_stale_fence_under_lock_keeps_second_writer_bytes(self):
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            original = pg.query
            fenced = {"bytes": None}

            def hooked(sql, params=None):
                if fenced["bytes"] is None:
                    write_manifest(root, challenge_state="fenced", authority_tx_id=1)
                    fenced["bytes"] = path.read_bytes()
                return original(sql, params)

            pg.query = hooked
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertIn(caught.exception.code, ("WRITE_AUTHORITY_FENCED", "AUTHORITY_CONFLICT"))
            self.assertEqual(path.read_bytes(), fenced["bytes"])
            self.assertNotIn("adopted_ops", path.read_text(encoding="utf-8"))
            self.assertGreaterEqual(len(lock_runs(docker)), 1)

    def test_dl21_signal_connect_schema_and_role_overlap_refuse(self):
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            before = path.read_bytes()
            pg.signal_backend = False
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_UNPROVABLE")
            self.assertEqual(path.read_bytes(), before)
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            before = path.read_bytes()
            pg.direct_connect = False
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_UNPROVABLE")
            self.assertEqual(path.read_bytes(), before)
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            before = path.read_bytes()
            pg.schema_create = False
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_UNPROVABLE")
            self.assertEqual(path.read_bytes(), before)
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            spec["managed_roles"] = ["mega_app", "mega_admin"]
            before = path.read_bytes()
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
            self.assertEqual(path.read_bytes(), before)

    def test_dl21_query_exception_is_unprovable(self):
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            before = path.read_bytes()
            pg.raise_query = PermissionError("permission denied for table pg_roles")
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_UNPROVABLE")
            self.assertEqual(path.read_bytes(), before)


    def test_dl21_migrator_probe_uses_full_dsn_and_distinct_endpoints(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path, spec, docker, pg = ready_world(root)
            spec["external_mega2_migrator_url"] = "postgresql://migrator_ext@db.internal:5432/mega_migrate"
            pg.role_oids["migrator_ext"] = 21
            pg.unreachable_hosts.add("unreachable.invalid")
            before = path.read_bytes()
            result = updater.precheck_foundations(spec, root, docker, pg, dry_run=True)
            self.assertTrue(result["dry_run"])
            self.assertEqual(pg.migrator_probes[-1], spec["external_mega2_migrator_url"])
            self.assertEqual(path.read_bytes(), before)
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path, spec, docker, pg = ready_world(root)
            spec["external_mega2_migrator_url"] = "postgresql://migrator_ext@unreachable.invalid:6543/mega_migrate"
            spec["external_admin_urls"] = {}
            pg.role_oids["migrator_ext"] = 21
            pg.unreachable_hosts.add("unreachable.invalid")
            before = path.read_bytes()
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
            self.assertEqual(path.read_bytes(), before)
            self.assertNotIn("adopted_ops", path.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path, spec, docker, pg = ready_world(root)
            spec["external_mega2_migrator_url"] = "postgresql://migrator_ext@db.internal:5432/mega_migrate"
            pg.role_oids["migrator_ext"] = 21
            before = path.read_bytes()

            class NoFactory:
                def __init__(self, inner):
                    self._inner = inner

                def query(self, sql, params=None):
                    return self._inner.query(sql, params)

                def query_in(self, database, sql, params=None):
                    return self._inner.query_in(database, sql, params)

            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, NoFactory(pg))
            self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
            self.assertEqual(path.read_bytes(), before)

    def test_dl21_dsn_decode_and_query_override_refuse(self):
        parsed = updater.parse_pg_dsn("postgresql://migrator@db.internal:5432/me%67a")
        self.assertEqual(parsed["database"], "mega")
        self.assertEqual(updater.parse_pg_dsn("postgresql://migr%61tor@db.internal:5432/mega")["user"], "migrator")
        for url in (
            "postgresql://migrator_ext@db.internal:5432/mega?user=mega_app",
            "postgresql://migrator_ext@db.internal:5432/x?user=migrator&dbname=mega",
            "postgresql://migrator@db.internal:5432/mega?host=other.internal",
            "postgresql://migrator@db.internal:5432/mega?hostaddr=10.0.0.9",
            "postgresql://migrator@db.internal:5432/mega?port=6543",
        ):
            with self.assertRaises(updater.UpdateError) as caught:
                updater.parse_pg_dsn(url)
            self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path, spec, docker, pg = ready_world(root)
            spec["external_mega2_migrator_url"] = "postgresql://migrator@db.internal:5432/me%67a"
            before = path.read_bytes()
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
            self.assertEqual(path.read_bytes(), before)

    def test_dl21_admin_edge_json_acl_and_inherited_membership(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path, spec, docker, pg = ready_world(root)
            pg.members = [{"parent": "mega_app", "member": "mega_admin", "inherit": False, "admin": True}]
            result = updater.precheck_foundations(spec, root, docker, pg)
            self.assertTrue(result["committed"])
            self.assertIn("update", result["adopted_ops"])
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path, spec, docker, pg = ready_world(root)
            before = path.read_bytes()
            pg.datacl["B"] = ["mega_app=c/postgres"]
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "MANAGED_ROLE_ON_FOREIGN_DB")
            self.assertEqual(path.read_bytes(), before)
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path, spec, docker, pg = ready_world(root)
            spec["managed_roles"] = ["mega-app"]
            pg.role_oids["mega-app"] = 42
            pg.datacl["B"] = '{"mega-app"=c/postgres}'
            before = path.read_bytes()
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "MANAGED_ROLE_ON_FOREIGN_DB")
            self.assertEqual(path.read_bytes(), before)
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path, spec, docker, pg = ready_world(root)
            before = path.read_bytes()
            pg.role_oids["reporting"] = 77
            pg.datacl["analytics"] = "{reporting=c/postgres}"
            pg.members = [{"parent": "reporting", "member": "mega_app", "inherit": True, "admin": False}]
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "MANAGED_ROLE_ON_FOREIGN_DB")
            self.assertEqual(path.read_bytes(), before)
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path, spec, docker, pg = ready_world(root)
            before = path.read_bytes()
            pg.datacl["B"] = "not-an-acl"
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_UNPROVABLE")
            self.assertEqual(path.read_bytes(), before)

    def test_dl21_active_admin_and_business_schema_create(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path, spec, docker, pg = ready_world(root)
            spec["external_admin_urls"]["megaui"] = "postgresql://postgres@db.internal:5432/postgres"
            pg.superuser_roles.add("postgres")
            before = path.read_bytes()
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
            self.assertEqual(path.read_bytes(), before)
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path, spec, docker, pg = ready_world(root)
            spec["managed_dbs"] = []
            before = path.read_bytes()
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
            self.assertEqual(path.read_bytes(), before)
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path, spec, docker, pg = ready_world(root)
            before = path.read_bytes()
            pg.schema_deny.add(("mega", "mega_app"))
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_UNPROVABLE")
            self.assertEqual(path.read_bytes(), before)
            self.assertTrue(any(params == ["mega_app"] for sql, params in pg.queries if sql == updater.SCHEMA_CREATE_SQL))

    def test_dl21_dual_lock_recheck_fence_and_tx_drift(self):
        import fcntl
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path, spec, docker, pg = ready_world(root)
            before = path.read_bytes()
            held = open(Path(root) / ".lock", "a+")
            fcntl.flock(held, fcntl.LOCK_EX)
            try:
                with self.assertRaises(updater.UpdateError) as caught:
                    updater.precheck_foundations(spec, root, docker, pg)
                self.assertEqual(caught.exception.code, "AUTHORITY_CONFLICT")
                self.assertEqual(path.read_bytes(), before)
                self.assertNotIn("adopted_ops", path.read_text(encoding="utf-8"))
            finally:
                fcntl.flock(held, fcntl.LOCK_UN)
                held.close()
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path, spec, docker, pg = ready_world(root)
            original = mf.acquire_lock

            def flip_after_lock(*args, **kwargs):
                handle = original(*args, **kwargs)
                pg.rolsuper = True
                return handle

            with mock.patch.object(mf, "acquire_lock", side_effect=flip_after_lock):
                with self.assertRaises(updater.UpdateError) as caught:
                    updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "CONTROL_ROLE_IS_SUPERUSER")
            self.assertNotIn("adopted_ops", path.read_text(encoding="utf-8"))
            self.assertNotIn("mega2-lock-mega2", docker.authority)
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path, spec, docker, pg = ready_world(root)
            original = mf.acquire_lock
            drifted = {"bytes": None}

            def drift_tx(*args, **kwargs):
                handle = original(*args, **kwargs)
                write_manifest(root, authority_tx_id=1)
                drifted["bytes"] = path.read_bytes()
                return handle

            with mock.patch.object(mf, "acquire_lock", side_effect=drift_tx):
                with self.assertRaises(updater.UpdateError) as caught:
                    updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "AUTHORITY_CONFLICT")
            self.assertEqual(path.read_bytes(), drifted["bytes"])
            self.assertNotIn("adopted_ops", path.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path, spec, docker, pg = ready_world(root)
            (Path(root) / "update-fence-state.json").write_text("{}", encoding="utf-8")
            docker.tags["mega2-rollback/mega2/mega2:1"] = spec["old_image_id"]
            before = path.read_bytes()
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "RESIDUAL_FENCE_STATE")
            self.assertEqual(path.read_bytes(), before)
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path, spec, docker, pg = ready_world(root)
            before = path.read_bytes()
            result = updater.precheck_foundations(spec, root, docker, pg, dry_run=True)
            self.assertTrue(result["dry_run"])
            self.assertFalse((Path(root) / ".lock").exists())
            self.assertEqual(lock_runs(docker), [])
            self.assertEqual(path.read_bytes(), before)

    def test_dl21_mixed_public_direct_connect_and_release_failure(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path, spec, docker, pg = ready_world(root)
            pg.public_connect = True
            pg.direct_connect = True
            result = updater.precheck_foundations(spec, root, docker, pg)
            self.assertTrue(result["committed"])
            self.assertIn("update", result["adopted_ops"])
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path, spec, docker, pg = ready_world(root)
            original = docker.run

            def fail_release(*args):
                if args[:2] == ("rm", "-f"):
                    return 1, "", "remove failed"
                return original(*args)

            docker.run = fail_release
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "LOCK_RELEASE_FAILED")
            self.assertTrue(caught.exception.committed)
            self.assertIn("update", path.read_text(encoding="utf-8"))
            self.assertIn("mega2-lock-mega2", docker.authority)


class Dl21RegressionTests(unittest.TestCase):
    def test_dl21_contradictory_update_fence_is_residual(self):
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            fence = Path(root) / "update-fence-state.json"
            fence.write_text(json.dumps({
                "schema": "mega2.update-fence-state.v1",
                "op": "restore",
                "project": "mega2",
                "tx_id": "other",
            }), encoding="utf-8")
            docker.tags["mega2-rollback/mega2/mega2:1"] = spec["old_image_id"]
            before = path.read_bytes()
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "RESIDUAL_FENCE_STATE")
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(lock_runs(docker), [])

    def test_dl21_database_b_reads_quoted_acl_settings_dependencies_and_inheritance(self):
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            spec["managed_roles"] = ["mega-app"]
            pg.role_oids["mega-app"] = 42
            pg.datacl["B"] = r'{"\"mega-app\"=c/postgres"}'
            before = path.read_bytes()
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg, dry_run=True)
            self.assertEqual(caught.exception.code, "MANAGED_ROLE_ON_FOREIGN_DB")
            self.assertEqual(path.read_bytes(), before)
        with tempfile.TemporaryDirectory() as root:
            _path, spec, docker, pg = ready_world(root)
            pg.db_settings["B"] = [{"role": 12, "config": ["work_mem=4MB"]}]
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg, dry_run=True)
            self.assertEqual(caught.exception.code, "MANAGED_ROLE_ON_FOREIGN_DB")
        with tempfile.TemporaryDirectory() as root:
            _path, spec, docker, pg = ready_world(root)
            pg.db_dependencies["B"] = ["mega_app"]
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg, dry_run=True)
            self.assertEqual(caught.exception.code, "MANAGED_ROLE_ON_FOREIGN_DB")
        with tempfile.TemporaryDirectory() as root:
            _path, spec, docker, pg = ready_world(root)
            pg.role_oids["shared"] = 77
            pg.members = [
                {"parent": "shared", "member": "mega_app", "inherit": True, "admin": False},
                {"parent": "shared", "member": "b_login", "inherit": True, "admin": False},
            ]
            pg.datacl["B"] = "{b_login=c/postgres}"
            pg.role_oids["b_login"] = 78
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg, dry_run=True)
            self.assertEqual(caught.exception.code, "MANAGED_ROLE_ON_FOREIGN_DB")

    def test_dl21_dry_run_requires_docker_and_interrupt_releases_locks(self):
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            before = path.read_bytes()
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, None, pg, dry_run=True)
            self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_UNPROVABLE")
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(lock_runs(docker), [])
        with tempfile.TemporaryDirectory() as root:
            _path, spec, docker, pg = ready_world(root)
            original = updater._run_external_proofs
            calls = {"n": 0}

            def boom(spec_arg, pg_arg, migrator_connect):
                calls["n"] += 1
                if calls["n"] > 1:
                    raise KeyboardInterrupt()
                return original(spec_arg, pg_arg, migrator_connect)

            updater._run_external_proofs = boom
            try:
                with self.assertRaises(KeyboardInterrupt):
                    updater.precheck_foundations(spec, root, docker, pg)
            finally:
                updater._run_external_proofs = original
            self.assertNotIn("mega2-lock-mega2", docker.authority)
            lock_path = Path(root) / ".lock"
            self.assertTrue(lock_path.exists())
            import fcntl
            fd = os.open(str(lock_path), os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


class Dl21FindingTests(unittest.TestCase):
    def _refuse(self, root, spec, docker, pg, code, **kwargs):
        path = Path(root) / "deployment-manifest.json"
        before = path.read_bytes() if path.exists() else None
        with self.assertRaises(updater.UpdateError) as caught:
            updater.precheck_foundations(spec, root, docker, pg, **kwargs)
        self.assertEqual(caught.exception.code, code)
        if before is not None:
            self.assertEqual(path.read_bytes(), before)
            self.assertNotIn("adopted_ops", path.read_text(encoding="utf-8"))
        return caught.exception

    def test_dl21_nonzero_image_scan_fails_closed_before_and_under_lock(self):
        for message in (
            "listing failed",
            "Error response from daemon: layer does not exist",
            "permission denied while trying to connect to the docker API",
        ):
            with tempfile.TemporaryDirectory() as root:
                path, spec, docker, pg = ready_world(root)
                docker.tags["mega2-rollback/mega2/mega2:1"] = spec["old_image_id"]
                original = docker.run

                def fail_images(*args, _original=original, _message=message):
                    if args and args[0] == "images":
                        return 1, "", _message
                    return _original(*args)

                docker.run = fail_images
                self._refuse(root, spec, docker, pg, "RESIDUAL_FENCE_STATE")
                self.assertEqual(lock_runs(docker), [])
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            original_run = docker.run
            original_lock = mf.acquire_lock

            def fail_after_lock(*args, **kwargs):
                handle = original_lock(*args, **kwargs)

                def fail_images(*call):
                    if call and call[0] == "images":
                        return 1, "", "listing failed"
                    return original_run(*call)

                docker.run = fail_images
                return handle

            with mock.patch.object(mf, "acquire_lock", side_effect=fail_after_lock):
                self._refuse(root, spec, docker, pg, "RESIDUAL_FENCE_STATE")
            self.assertGreaterEqual(len(lock_runs(docker)), 1)
            self.assertNotIn("adopted_ops", path.read_text(encoding="utf-8"))

    def test_dl21_foreign_update_fence_without_resume_is_residual(self):
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            (Path(root) / "update-fence-state.json").write_text(json.dumps({
                "schema": "mega2.update-fence-state.v1",
                "op": "update",
                "project": "mega2",
                "tx_id": "other",
            }), encoding="utf-8")
            docker.tags["mega2-candidate/mega2/app:orphan"] = spec["old_image_id"]
            self._refuse(root, spec, docker, pg, "RESIDUAL_FENCE_STATE")
            self.assertEqual(lock_runs(docker), [])
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            spec["resume_tx_id"] = "tx001"
            (Path(root) / "update-fence-state.json").write_text(json.dumps({
                "schema": "mega2.update-fence-state.v1",
                "op": "update",
                "project": "other",
                "tx_id": "tx001",
            }), encoding="utf-8")
            self._refuse(root, spec, docker, pg, "RESIDUAL_FENCE_STATE")
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            spec["resume_tx_id"] = "tx001"
            (Path(root) / "update-fence-state.json").write_text(json.dumps({
                "schema": "other.schema",
                "op": "update",
                "project": "mega2",
                "tx_id": "tx001",
            }), encoding="utf-8")
            self._refuse(root, spec, docker, pg, "RESIDUAL_FENCE_STATE")

    def test_dl21_own_rollback_file_allows_matching_resume(self):
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            spec["resume_tx_id"] = "tx001"
            (Path(root) / "update-fence-state.json").write_text(json.dumps({
                "schema": "mega2.update-fence-state.v1",
                "op": "update",
                "project": "mega2",
                "tx_id": "tx001",
            }), encoding="utf-8")
            (Path(root) / "rollback-compose-tx001.yml").write_text("services: {}\n", encoding="utf-8")
            result = updater.precheck_foundations(spec, root, docker, pg)
            self.assertTrue(result["committed"])
            self.assertIn("update", result["adopted_ops"])
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            (Path(root) / "update-fence-state.json").write_text(json.dumps({
                "schema": "mega2.update-fence-state.v1",
                "op": "update",
                "project": "mega2",
                "tx_id": "tx001",
            }), encoding="utf-8")
            (Path(root) / "rollback-compose-tx001.yml").write_text("services: {}\n", encoding="utf-8")
            self._refuse(root, spec, docker, pg, "RESIDUAL_FENCE_STATE")

    def test_dl21_malformed_database_b_acl_is_unprovable(self):
        for acl in (["mega_app=c"], "{mega_app=c}"):
            with tempfile.TemporaryDirectory() as root:
                path, spec, docker, pg = ready_world(root)
                pg.datacl["B"] = acl
                refused = self._refuse(root, spec, docker, pg, "BACKUP_CONSISTENCY_UNPROVABLE")
                self.assertEqual(refused.code, "BACKUP_CONSISTENCY_UNPROVABLE")

    def test_dl21_export_and_db_init_roles_are_control_roles(self):
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            spec["external_export_url"] = spec["business_dsn"]
            refused = self._refuse(root, spec, docker, pg, "UPDATE_PRECHECK_FAILED")
            self.assertEqual(refused.code, "UPDATE_PRECHECK_FAILED")
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            spec["external_db_init_admin_url"] = spec["business_dsn"]
            self._refuse(root, spec, docker, pg, "UPDATE_PRECHECK_FAILED")
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            spec["external_export_url"] = "postgresql://exporter@db.internal:5432/postgres"
            pg.role_oids["exporter"] = 30
            pg.connect_deny.add("exporter")
            self._refuse(root, spec, docker, pg, "BACKUP_CONSISTENCY_UNPROVABLE")
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            spec["external_db_init_admin_url"] = "postgresql://dbinit@db.internal:5432/postgres"
            pg.role_oids["dbinit"] = 31
            pg.connect_deny.add("dbinit")
            self._refuse(root, spec, docker, pg, "BACKUP_CONSISTENCY_UNPROVABLE")

    def test_dl21_schema_create_is_checked_on_each_role_target(self):
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            pg.schema_deny.add(("megaui", "mega_app"))
            before = path.read_bytes()
            result = updater.precheck_foundations(spec, root, docker, pg, dry_run=True)
            self.assertTrue(result["dry_run"])
            self.assertEqual(path.read_bytes(), before)
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            spec["managed_roles"] = ["mega_app", "megaui_app"]
            spec["megaui_dsn"] = "postgresql://megaui_app@db.internal:5432/megaui"
            pg.role_oids["megaui_app"] = 44
            pg.schema_deny.update({("megaui", "mega_app"), ("mega", "megaui_app")})
            result = updater.precheck_foundations(spec, root, docker, pg, dry_run=True)
            self.assertTrue(result["dry_run"])
            before = path.read_bytes()
            pg.schema_deny.add(("megaui", "megaui_app"))
            self._refuse(root, spec, docker, pg, "BACKUP_CONSISTENCY_UNPROVABLE")
            self.assertEqual(path.read_bytes(), before)

    def test_dl21_unrelated_database_b_setting_is_not_a_false_refusal(self):
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            pg.role_oids["other_app"] = 99
            pg.db_settings["B"] = [{"role": 99, "config": ["work_mem=4MB"]}]
            before = path.read_bytes()
            result = updater.precheck_foundations(spec, root, docker, pg, dry_run=True)
            self.assertTrue(result["dry_run"])
            self.assertFalse(result["committed"])
            self.assertEqual(path.read_bytes(), before)

    def test_dl21_unparsable_cycle_dsn_fails_closed(self):
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            spec["external_mega2_migrator_url"] = spec["business_dsn"]
            refused = self._refuse(root, spec, docker, pg, "UPDATE_PRECHECK_FAILED")
            self.assertEqual(refused.code, "UPDATE_PRECHECK_FAILED")
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            spec["business_dsn"] = spec["business_dsn"] + "?options=-csearch_path%3Dx"
            spec["external_mega2_migrator_url"] = (
                "postgresql://mega_app@db.internal:5432/mega?application_name=app"
            )
            self._refuse(root, spec, docker, pg, "UPDATE_PRECHECK_FAILED")
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            spec["external_admin_urls"]["storage-only"] = (
                "postgresql://mega_admin@db.internal:5432/postgres?options=-csearch_path%3Dx"
            )
            spec["external_mega2_migrator_url"] = "postgresql://migrator_ext@db.internal:5432/mega_migrate"
            pg.role_oids["migrator_ext"] = 21
            self._refuse(root, spec, docker, pg, "UPDATE_PRECHECK_FAILED")

    def test_dl21_interrupt_during_lock_release_frees_the_root_flock(self):
        import fcntl
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            original = mf.release_lock

            def interrupted_release(*args):
                original(*args)
                raise KeyboardInterrupt()

            mf.release_lock = interrupted_release
            try:
                with self.assertRaises(KeyboardInterrupt):
                    updater.precheck_foundations(spec, root, docker, pg)
            finally:
                mf.release_lock = original
            lock_path = Path(root) / ".lock"
            self.assertTrue(lock_path.exists())
            fd = os.open(str(lock_path), os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
            self.assertIn("update", path.read_text(encoding="utf-8"))

    def test_dl21_symlinked_root_lock_does_not_follow(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw) / "authority"
            root.mkdir()
            outside = Path(raw) / "outside.lock"
            outside.write_text("keep\n", encoding="utf-8")
            path, spec, docker, pg = ready_world(root)
            (root / ".lock").symlink_to(outside)
            before = path.read_bytes()
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "AUTHORITY_CONFLICT")
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(outside.read_text(encoding="utf-8"), "keep\n")
            self.assertTrue((root / ".lock").is_symlink())

    def test_dl21_standalone_inspect_does_not_raise_name_error(self):
        with tempfile.TemporaryDirectory() as raw:
            home = Path(raw)
            root = home / "authority"
            root.mkdir()
            ready_world(root)
            env = os.environ.copy()
            env["HOME"] = str(home)
            env["TMPDIR"] = str(home)
            env["MEGA2_DEPLOY_DIR"] = str(home)
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            manifest = Path(__file__).resolve().parents[1] / "deploy_local" / "py" / "manifest.py"
            proc = subprocess.run(
                [
                    sys.executable, "-I", "-B", str(manifest), "inspect",
                    "--authority-root", str(root), "--project", "mega2", "--op", "update",
                ],
                capture_output=True,
                text=True,
                env=env,
            )
            combined = proc.stdout + proc.stderr
            self.assertNotIn("NameError", combined)
            self.assertNotIn("WRITE_DISABLED_CHALLENGE_STATES is not defined", combined)
            if proc.stdout.strip().startswith("{"):
                payload = json.loads(proc.stdout)
                self.assertEqual(payload.get("op"), "update")
                self.assertIn("allowed", payload)
            else:
                self.assertIn("DAEMON_UNREACHABLE", combined)
                self.assertNotIn("NameError", proc.stderr)

    def test_dl21_observed_counts_and_identity_proofs_are_required(self):
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            result = updater.precheck_foundations(spec, root, docker, pg, dry_run=True)
            self.assertGreater(result["docker_calls"], 0)
            self.assertEqual(result["write_locks"], 0)
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            docker = RunOnlyDocker(docker)
            result = updater.precheck_foundations(spec, root, docker, pg)
            self.assertTrue(result["committed"])
            self.assertGreater(result["docker_calls"], 0)
            self.assertGreaterEqual(result["write_locks"], 1)
            self.assertGreater(result["adoption_docker_calls"], 0)
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            pg.current_role = "someone_else"
            self._refuse(root, spec, docker, pg, "UPDATE_PRECHECK_FAILED")
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            spec["external_mega2_migrator_url"] = "postgresql://migrator_ext@db.internal:5432/mega_migrate"
            pg.role_oids["migrator_ext"] = 21
            original = pg.migrator_connect

            def wrong_identity(dsn):
                session = original(dsn)
                inner = session.query

                def query(sql, params=None):
                    rows = inner(sql, params)
                    if "current_user AS role" in sql:
                        return [["other_role", "mega_migrate"]]
                    return rows

                session.query = query
                return session

            pg.migrator_connect = wrong_identity
            self._refuse(root, spec, docker, pg, "UPDATE_PRECHECK_FAILED")
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            spec["external_mega2_migrator_url"] = "postgresql://migrator_ext@db.internal:5432/mega_migrate"
            pg.role_oids["migrator_ext"] = 21
            original = pg.migrator_connect

            def empty_probe(dsn):
                session = original(dsn)
                inner = session.query

                def query(sql, params=None):
                    if sql.startswith("SELECT 1"):
                        return []
                    return inner(sql, params)

                session.query = query
                return session

            pg.migrator_connect = empty_probe
            self._refuse(root, spec, docker, pg, "UPDATE_PRECHECK_FAILED")
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            pg.connect_deny.add("migrator")
            self._refuse(root, spec, docker, pg, "BACKUP_CONSISTENCY_UNPROVABLE")
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            pg.extra_databases["B"] = "mega_app"
            self._refuse(root, spec, docker, pg, "MANAGED_ROLE_ON_FOREIGN_DB")
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(root)
            original = mf.acquire_lock

            def plant_fence(*args, **kwargs):
                handle = original(*args, **kwargs)
                (Path(root) / "backup-fence-state.json").write_text("{}\n", encoding="utf-8")
                return handle

            with mock.patch.object(mf, "acquire_lock", side_effect=plant_fence):
                self._refuse(root, spec, docker, pg, "RESIDUAL_FENCE_STATE")
            self.assertGreaterEqual(len(lock_runs(docker)), 1)

    def test_dl21_production_bundle_omits_test_doubles(self):
        bundle = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        text = bundle.read_text(encoding="utf-8")
        self.assertNotIn("class InMemoryDocker", text)
        self.assertNotIn("class InMemoryPg", text)
        self.assertNotIn("def open_world", text)
        source = Path(__file__).resolve().parents[1] / "deploy_local" / "py" / "updater.py"
        body = source.read_text(encoding="utf-8")
        self.assertNotIn("class InMemoryDocker", body)
        self.assertNotIn("def open_world", body)
        self.assertNotIn("B_DATACL_SQL", body)


class ShellEntryPointTests(unittest.TestCase):
    """`sh_40_ops.sh` keeps `update` wired into the updater module."""

    def _env(self, home):
        env = os.environ.copy()
        env["HOME"] = str(home)
        env["TMPDIR"] = str(home)
        env["MEGA2_DEPLOY_DIR"] = str(home)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env.pop("MEGA2_UPDATE_CHECK_NETWORK", None)
        return env

    def test_dl21_update_entry_point_dispatches(self):
        with tempfile.TemporaryDirectory() as home:
            env = self._env(home)
            sh = Path(__file__).resolve().parents[2] / "scripts" / "deploy_local" / "sh_40_ops.sh"
            checked = subprocess.run(
                ["bash", str(sh), "update", "--check"],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(checked.returncode, 0, checked.stderr)
            self.assertIn("UPDATE_CHECK_READONLY", checked.stdout)
            self.assertIn("compose_status=", checked.stdout)
            self.assertNotIn("UPDATE_CHECK_NOT_YET_ENABLED", checked.stdout + checked.stderr)
            duplicate = subprocess.run(
                ["bash", str(sh), "update", "--check", "--check"],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(duplicate.returncode, 2, duplicate.stdout)
            self.assertIn("UNKNOWN_ARGUMENT", duplicate.stderr)
            plain = subprocess.run(
                ["bash", str(sh), "update", "--dry-run"],
                capture_output=True,
                text=True,
                env=env,
            )
            if updater.UPDATE_CLI_OPEN:
                self.assertEqual(plain.returncode, 0, plain.stderr)
                self.assertIn("UPDATE_DRY_RUN_PREFLIGHT", plain.stdout)
            else:
                self.assertEqual(plain.returncode, 2, plain.stderr)
                self.assertIn("UPDATE_NOT_YET_ENABLED", plain.stderr)
            bundle = Path(__file__).resolve().parents[2] / "deploy-local.sh"
            closed = subprocess.run(
                [str(bundle), "--non-interactive", "update"],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertNotEqual(closed.returncode, 0)
            self.assertIn("UPDATE_NOT_YET_ENABLED", closed.stdout + closed.stderr)
