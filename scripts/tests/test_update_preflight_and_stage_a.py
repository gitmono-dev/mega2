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
from deploy_local.py import manifest as mf
from deploy_local.py import updater


def _isolated_update(argv):
    # HOME, the preview parent (TMPDIR) and the deployment directory are
    # sibling private directories: the installer refuses a preview parent that
    # sits inside the real deployment directory (INSECURE_PREVIEW).
    with tempfile.TemporaryDirectory() as raw:
        sandbox = Path(raw).resolve()
        os.chmod(sandbox, 0o700)
        home, tmp, deploy = sandbox / "home", sandbox / "tmp", sandbox / "deploy"
        for path in (home, tmp, deploy):
            path.mkdir(mode=0o700)
        env = os.environ.copy()
        env.update({
            "HOME": str(home),
            "TMPDIR": str(tmp),
            "MEGA2_DEPLOY_DIR": str(deploy),
            "MEGA2_PROJECT": "mega2",
        })
        for key in (
            "MEGA2_UPDATE_PG_DSN",
            "MEGA2_PG_DSN",
            "MEGA2_UPDATE_CANDIDATE_DIGEST",
            "MEGA2_UPDATE_CANDIDATES",
        ):
            env.pop(key, None)
        return subprocess.run(argv, capture_output=True, text=True, env=env)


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


def ready_world(self, root, **manifest_overrides):
    path = write_manifest(root, **manifest_overrides)
    spec, docker, pg = updater.open_world()
    docker.seed_v1_anchors(
        spec["project"],
        manifest_overrides.get("deployment_id", "dep-fixture"),
        str(Path(root)),
    )
    self.enterContext(mock.patch.dict(os.environ, {"MEGA2_LOCAL_AUTHORITY_DIR": str(Path(root) / "local-authority")}))
    updater._manifest().establish_local_authority_record(
        json.loads(path.read_text(encoding="utf-8"))["deployment_id"], spec["project"], root, docker
    )
    docker.calls.clear()  # Measure only calls made after fixture setup.
    return path, spec, docker, pg


def assert_no_update_state(test, path, root):
    """No update field or value was written; the fixture's own root path is exempt.

    `authority_root` is the temporary root, so it may contain `update` when
    TMPDIR does; it is checked for equality instead of by substring.
    """
    document = json.loads(path.read_text(encoding="utf-8"))
    test.assertEqual(document.get("authority_root"), str(Path(root)))

    def walk(node, where):
        if isinstance(node, dict):
            for key, value in node.items():
                test.assertNotIn("update", str(key).lower(), where + "/" + str(key))
                if where == "" and key == "authority_root":
                    continue
                walk(value, where + "/" + str(key))
        elif isinstance(node, list):
            for index, item in enumerate(node):
                walk(item, "{0}[{1}]".format(where, index))
        elif isinstance(node, str):
            test.assertNotIn("update", node.lower(), where)

    walk(document, "")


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
                path, spec, docker, pg = ready_world(self, root, challenge_state=state)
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
            path, spec, docker, pg = ready_world(self, root)
            (Path(root) / "backup-fence-state.json").write_text("{}\n", encoding="utf-8")
            before = updater.file_snapshot(root)
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "RESIDUAL_FENCE_STATE")
            self.assertEqual(updater.file_snapshot(root), before)
            self.assertEqual(pg.queries, [])
            self.assertEqual(docker.calls, [])
            self.assertEqual(path.read_bytes(), before["deployment-manifest.json"])

    def test_dl21_migrator_url_is_syntax_only(self):
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(self, root)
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
            path, spec, docker, pg = ready_world(self, root)
            spec["external_mega2_migrator_url"] = "https://migrator.internal/job"
            before = path.read_bytes()
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
            self.assertEqual(path.read_bytes(), before)
            self.assertNotIn("adopted_ops", path.read_text(encoding="utf-8"))

    def test_dl21_pre_backup_flag_rejected_before_disk(self):
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(self, root)
            before = path.read_bytes()
            with mock.patch.object(updater, "file_snapshot", side_effect=AssertionError("disk touched")):
                for flag in ("--skip-pre-backup", "--skip-pre-backup=true"):
                    with self.assertRaises(updater.UpdateError) as caught:
                        updater.precheck_foundations(spec, root, docker, pg, argv=[flag])
                    self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(pg.queries, [])
            self.assertEqual(docker.calls, [])
            self.assertEqual(list(Path(root).glob("*compose*")), [])

    def test_dl21_control_role_must_not_be_superuser(self):
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(self, root)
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
            path, spec, docker, pg = ready_world(self, root)
            before = path.read_bytes()
            pg.foreign_roles = True
            pg.b_connect = True
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "MANAGED_ROLE_ON_FOREIGN_DB")
            self.assertEqual(path.read_bytes(), before)
            assert_no_update_state(self, path, root)
            member_queries = [(sql, params) for sql, params in pg.queries if "pg_auth_members" in sql]
            self.assertTrue(member_queries)
            self.assertTrue(any("AS parent" in sql for sql, _params in member_queries))

    def test_dl21_adoption_commits_only_after_precheck(self):
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(self, root)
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
            path, spec, docker, pg = ready_world(self, root)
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
                path, spec, docker, pg = ready_world(self, root)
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
            path, spec, docker, pg = ready_world(self, root)
            before = path.read_bytes()
            pg.dict_rows = True
            result = updater.precheck_foundations(spec, root, docker, pg, dry_run=True)
            self.assertTrue(result["dry_run"])
            self.assertEqual(path.read_bytes(), before)
        for flag in ("public_connect", "inherited_connect"):
            with tempfile.TemporaryDirectory() as root:
                path, spec, docker, pg = ready_world(self, root)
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
            path, spec, docker, pg = ready_world(self, root)
            before = path.read_bytes()
            pg.foreign_sessions = True
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "MANAGED_ROLE_ON_FOREIGN_DB")
            self.assertEqual(path.read_bytes(), before)
            self.assertTrue(any("pg_stat_activity" in sql for sql, _ in pg.queries))
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(self, root)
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
                path, spec, docker, pg = ready_world(self, root)
                spec["external_mega2_migrator_url"] = url
                before = path.read_bytes()
                with self.assertRaises(updater.UpdateError) as caught:
                    updater.precheck_foundations(spec, root, docker, pg)
                self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
                self.assertEqual(path.read_bytes(), before)
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(self, root)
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
            path, spec, inner, pg = ready_world(self, root)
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
            spec, docker, pg = updater.open_world()
            before = path.read_bytes()
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "AUTHORITY_CONFLICT")
            self.assertEqual(path.read_bytes(), before)
            self.assertNotIn("adopted_ops", path.read_text(encoding="utf-8"))

    def test_dl21_legacy_adoption_creates_anchors_after_precheck(self):
        with tempfile.TemporaryDirectory() as root:
            spec, docker, pg = updater.open_world()
            self.enterContext(mock.patch.dict(os.environ, {
                "MEGA2_LOCAL_AUTHORITY_DIR": str(Path(root) / "local-authority"),
            }))
            (Path(root) / "deploy-local.compose.yml").write_text(
                "name: mega2\nservices:\n  mega2:\n    image: mega2:legacy\n", encoding="utf-8"
            )
            self.assertFalse((Path(root) / "deployment-manifest.json").exists())
            result = updater.precheck_foundations(spec, root, docker, pg)
            self.assertTrue(result["committed"])
            self.assertIn("update", result["adopted_ops"])
            self.assertTrue((Path(root) / "deployment-manifest.json").is_file())
            self.assertIn("mega2-auth-mega2", docker.authority)
            self.assertIn("mega2-auth-mega2", docker.volumes)
            self.assertIn(
                {"Type": "volume", "Name": "mega2-auth-mega2", "Destination": mf.PIN_MOUNT_TARGET, "RW": False},
                docker.authority["mega2-auth-mega2"]["Mounts"],
            )
            self.assertGreater(result["adoption_docker_calls"], 0)
            self.assertGreaterEqual(result["write_locks"], 1)
            self.assertFalse((Path(root) / ".claim-intent.json").exists())

    def test_dl21_stale_fence_under_lock_keeps_second_writer_bytes(self):
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(self, root)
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
            path, spec, docker, pg = ready_world(self, root)
            before = path.read_bytes()
            pg.signal_backend = False
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_UNPROVABLE")
            self.assertEqual(path.read_bytes(), before)
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(self, root)
            before = path.read_bytes()
            pg.direct_connect = False
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_UNPROVABLE")
            self.assertEqual(path.read_bytes(), before)
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(self, root)
            before = path.read_bytes()
            pg.schema_create = False
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_UNPROVABLE")
            self.assertEqual(path.read_bytes(), before)
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(self, root)
            spec["managed_roles"] = ["mega_app", "mega_admin"]
            before = path.read_bytes()
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
            self.assertEqual(path.read_bytes(), before)

    def test_dl21_query_exception_is_unprovable(self):
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(self, root)
            before = path.read_bytes()
            pg.raise_query = PermissionError("permission denied for table pg_roles")
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_UNPROVABLE")
            self.assertEqual(path.read_bytes(), before)


    def test_dl21_migrator_probe_uses_full_dsn_and_distinct_endpoints(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path, spec, docker, pg = ready_world(self, root)
            spec["external_mega2_migrator_url"] = "postgresql://migrator_ext@db.internal:5432/mega_migrate"
            pg.role_oids["migrator_ext"] = 21
            pg.unreachable_hosts.add("unreachable.invalid")
            before = path.read_bytes()
            result = updater.precheck_foundations(spec, root, docker, pg, dry_run=True)
            self.assertTrue(result["dry_run"])
            self.assertEqual(pg.migrator_probes[-1], spec["external_mega2_migrator_url"])
            self.assertEqual(path.read_bytes(), before)
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path, spec, docker, pg = ready_world(self, root)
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
            path, spec, docker, pg = ready_world(self, root)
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
            path, spec, docker, pg = ready_world(self, root)
            spec["external_mega2_migrator_url"] = "postgresql://migrator@db.internal:5432/me%67a"
            before = path.read_bytes()
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
            self.assertEqual(path.read_bytes(), before)

    def test_dl21_admin_edge_json_acl_and_inherited_membership(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path, spec, docker, pg = ready_world(self, root)
            pg.members = [{"parent": "mega_app", "member": "mega_admin", "inherit": False, "admin": True}]
            result = updater.precheck_foundations(spec, root, docker, pg)
            self.assertTrue(result["committed"])
            self.assertIn("update", result["adopted_ops"])
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path, spec, docker, pg = ready_world(self, root)
            before = path.read_bytes()
            pg.datacl["B"] = ["mega_app=c/postgres"]
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "MANAGED_ROLE_ON_FOREIGN_DB")
            self.assertEqual(path.read_bytes(), before)
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path, spec, docker, pg = ready_world(self, root)
            spec["managed_roles"] = ["mega-app"]
            pg.role_oids["mega-app"] = 42
            pg.datacl["B"] = '{"mega-app"=c/postgres}'
            before = path.read_bytes()
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "MANAGED_ROLE_ON_FOREIGN_DB")
            self.assertEqual(path.read_bytes(), before)
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path, spec, docker, pg = ready_world(self, root)
            before = path.read_bytes()
            pg.role_oids["reporting"] = 77
            pg.datacl["analytics"] = "{reporting=c/postgres}"
            pg.members = [{"parent": "reporting", "member": "mega_app", "inherit": True, "admin": False}]
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "MANAGED_ROLE_ON_FOREIGN_DB")
            self.assertEqual(path.read_bytes(), before)
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path, spec, docker, pg = ready_world(self, root)
            before = path.read_bytes()
            pg.datacl["B"] = "not-an-acl"
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_UNPROVABLE")
            self.assertEqual(path.read_bytes(), before)

    def test_dl21_active_admin_and_business_schema_create(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path, spec, docker, pg = ready_world(self, root)
            spec["external_admin_urls"]["megaui"] = "postgresql://postgres@db.internal:5432/postgres"
            pg.superuser_roles.add("postgres")
            before = path.read_bytes()
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
            self.assertEqual(path.read_bytes(), before)
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path, spec, docker, pg = ready_world(self, root)
            spec["managed_dbs"] = []
            before = path.read_bytes()
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
            self.assertEqual(path.read_bytes(), before)
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path, spec, docker, pg = ready_world(self, root)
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
            path, spec, docker, pg = ready_world(self, root)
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
            path, spec, docker, pg = ready_world(self, root)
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
            path, spec, docker, pg = ready_world(self, root)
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
            path, spec, docker, pg = ready_world(self, root)
            (Path(root) / "update-fence-state.json").write_text("{}", encoding="utf-8")
            docker.tags["mega2-rollback/mega2/mega2:1"] = spec["old_image_id"]
            before = path.read_bytes()
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "RESIDUAL_FENCE_STATE")
            self.assertEqual(path.read_bytes(), before)
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path, spec, docker, pg = ready_world(self, root)
            before = path.read_bytes()
            result = updater.precheck_foundations(spec, root, docker, pg, dry_run=True)
            self.assertTrue(result["dry_run"])
            self.assertFalse((Path(root) / ".lock").exists())
            self.assertEqual(lock_runs(docker), [])
            self.assertEqual(path.read_bytes(), before)

    def test_dl21_mixed_public_direct_connect_and_release_failure(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path, spec, docker, pg = ready_world(self, root)
            pg.public_connect = True
            pg.direct_connect = True
            result = updater.precheck_foundations(spec, root, docker, pg)
            self.assertTrue(result["committed"])
            self.assertIn("update", result["adopted_ops"])
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path, spec, docker, pg = ready_world(self, root)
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


DOCKER_STUB = """#!/bin/sh
printf '%s\\n' "$*" >> "$DOCKER_LOG"
[ "$1 $2" = "image inspect" ] && printf '[{"Id": "sha256:%064d"}]\\n' 1
case "$1 $2" in inspect*|"volume inspect") echo "Error: No such object" >&2; exit 1;; esac
exit 0
"""


class Dl21PublicRouteTests(unittest.TestCase):
    """The shipped command refuses before it cleans up, pulls or locks."""

    def _update(self, *flags, residue=()):
        raw = tempfile.TemporaryDirectory()
        self.addCleanup(raw.cleanup)
        base = Path(raw.name).resolve()
        for name in ("home", "tmp", "bin", "deploy"):
            (base / name).mkdir(mode=0o700)
        root = base / "deploy" / "secrets" / "mega2"
        root.mkdir(parents=True, mode=0o700)
        write_manifest(root)
        for name in ("stage-b-backup-tx0000000a-0.sql", "stage-b-pg-tx0000000a.env", *residue):
            (root / name).write_bytes(b"kept " + name.encode("ascii"))
        stub = base / "bin" / "docker"
        stub.write_text(DOCKER_STUB, encoding="utf-8")
        stub.chmod(0o755)
        log = base / "docker.log"
        log.write_text("", encoding="utf-8")
        before = {path.name: path.read_bytes() for path in root.iterdir()}
        env = {key: value for key, value in os.environ.items() if not key.startswith("MEGA2_")}
        env.update(HOME=str(base / "home"), TMPDIR=str(base / "tmp"), DOCKER_LOG=str(log),
                   PATH="%s:%s" % (base / "bin", os.environ["PATH"]), MEGA2_DEPLOY_DIR=str(base / "deploy"),
                   MEGA2_PROJECT="mega2", MEGA2_UPDATE_PG_DSN="postgresql://mega_admin:x@127.0.0.1:1/mega",
                   MEGA2_UPDATE_CANDIDATE_DIGEST="a" * 64)
        sh = Path(__file__).resolve().parents[1] / "deploy_local" / "sh_40_ops.sh"
        proc = subprocess.run(["bash", str(sh), "update", *flags], capture_output=True, text=True, env=env)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertEqual({path.name: path.read_bytes() for path in root.iterdir()}, before)
        calls = [line.split() for line in log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([call for call in calls if call[0] not in ("ps", "images", "inspect", "volume", "version", "info")
                          and call[:2] != ["image", "inspect"]
                          or call[:2] in (["volume", "create"], ["volume", "rm"])], [])
        return json.loads(proc.stderr.strip().splitlines()[-1])["error"]

    def test_dl21_orphan_compose_residue_blocks_before_cleanup(self):
        for name in ("rollback-compose-txdeadbeef.yml", "candidate-compose-txdeadbeef.yml"):
            for flags in ((), ("--dry-run",)):
                with self.subTest(name=name, flags=flags):
                    error = self._update(*flags, residue=(name,))
                    self.assertEqual((error["code"], error["message"]), ("RESIDUAL_FENCE_STATE", name))

    def test_dl21_refused_authority_blocks_before_cleanup(self):
        # The engine answers, but it has no authority anchor of this project.
        error = self._update()
        self.assertEqual((error["code"], error["message"]), ("AUTHORITY_CONFLICT", "authority volume is missing"))

    def test_dl21_pre_backup_bypass_has_its_own_code(self):
        for flag in ("--skip-pre-backup", "--skip-pre-backup=true"):
            with self.assertRaises(updater.UpdateError) as caught:
                updater.parse_update_args(["update", flag])
            self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
        with self.assertRaises(updater.UpdateError) as other:
            updater.parse_update_args(["update", "--skip-pre"])
        self.assertEqual(other.exception.code, "UNKNOWN_ARGUMENT")


class Dl21RegressionTests(unittest.TestCase):
    def test_dl21_contradictory_update_fence_is_residual(self):
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(self, root)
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
            path, spec, docker, pg = ready_world(self, root)
            before = path.read_bytes()
            spec["managed_roles"] = ["mega-app"]
            pg.role_oids["mega-app"] = 42
            pg.datacl["B"] = r'{"\"mega-app\"=c/postgres"}'
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg, dry_run=True)
            self.assertEqual(caught.exception.code, "MANAGED_ROLE_ON_FOREIGN_DB")
            self.assertEqual(path.read_bytes(), before)
        with tempfile.TemporaryDirectory() as root:
            _path, spec, docker, pg = ready_world(self, root)
            pg.db_settings["B"] = [{"role": 12, "config": ["work_mem=4MB"]}]
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg, dry_run=True)
            self.assertEqual(caught.exception.code, "MANAGED_ROLE_ON_FOREIGN_DB")
        with tempfile.TemporaryDirectory() as root:
            _path, spec, docker, pg = ready_world(self, root)
            pg.db_dependencies["B"] = ["mega_app"]
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg, dry_run=True)
            self.assertEqual(caught.exception.code, "MANAGED_ROLE_ON_FOREIGN_DB")
        with tempfile.TemporaryDirectory() as root:
            _path, spec, docker, pg = ready_world(self, root)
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
            path, spec, docker, pg = ready_world(self, root)
            before = path.read_bytes()
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, None, pg, dry_run=True)
            self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_UNPROVABLE")
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(lock_runs(docker), [])
        with tempfile.TemporaryDirectory() as root:
            _path, spec, docker, pg = ready_world(self, root)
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


class Dl137Tests(unittest.TestCase):
    def test_dl137_missing_createrole_refuses_dry_run(self):
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(self, root)
            before = path.read_bytes()
            pg.rolcreaterole = False
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg, dry_run=True)
            self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_UNPROVABLE")
            self.assertEqual(path.read_bytes(), before)
            self.assertNotIn("adopted_ops", path.read_text(encoding="utf-8"))
            self.assertEqual(mutating_calls(docker), [])
            self.assertEqual(lock_runs(docker), [])
            role_queries = [(sql, params) for sql, params in pg.queries if "rolcreaterole" in sql]
            self.assertTrue(role_queries)
            self.assertEqual(role_queries[0][1], [spec["control_role"]])
            self.assertTrue(any("pg_catalog.pg_roles" in sql for sql, _params in role_queries))
            self.assertFalse(any("pg_authid" in sql for sql, _params in pg.queries))

    def test_dl137_missing_createrole_refuses_commit(self):
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(self, root)
            before = path.read_bytes()
            pg.rolcreaterole = False
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg, dry_run=False)
            self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_UNPROVABLE")
            self.assertEqual(path.read_bytes(), before)
            self.assertNotIn("adopted_ops", path.read_text(encoding="utf-8"))
            self.assertEqual(mutating_calls(docker), [])
            self.assertEqual(lock_runs(docker), [])
            role_queries = [(sql, params) for sql, params in pg.queries if "rolcreaterole" in sql]
            self.assertTrue(role_queries)
            self.assertEqual(role_queries[0][1], [spec["control_role"]])
            self.assertTrue(any("pg_catalog.pg_roles" in sql for sql, _params in role_queries))
            self.assertFalse(any("pg_authid" in sql for sql, _params in pg.queries))

    def test_dl137_createrole_requires_affirmative_catalog_evidence(self):
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(self, root)
            before = path.read_bytes()
            pg.rolcreaterole = "f"
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg, dry_run=True)
            self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_UNPROVABLE")
            self.assertEqual(path.read_bytes(), before)
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(self, root)
            before = path.read_bytes()
            original = pg.query

            def empty_createrole(sql, params=None):
                if "rolcreaterole" in sql:
                    pg.queries.append((sql, list(params or [])))
                    return []
                return original(sql, params)

            pg.query = empty_createrole
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_UNPROVABLE")
            self.assertEqual(path.read_bytes(), before)
            self.assertNotIn("adopted_ops", path.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(self, root)
            before = path.read_bytes()
            pg.raise_query = PermissionError("permission denied for table pg_roles")
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg, dry_run=True)
            self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_UNPROVABLE")
            self.assertEqual(path.read_bytes(), before)
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(self, root)
            before = path.read_bytes()
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, None)
            self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_UNPROVABLE")
            self.assertEqual(path.read_bytes(), before)
            spec["control_role"] = "nobody"
            spec["external_admin_urls"] = {
                "storage-only": "postgresql://nobody@db.internal:5432/postgres",
                "megaui": "postgresql://nobody@db.internal:5432/postgres",
            }
            pg.current_role = "nobody"
            pg.role_oids["nobody"] = 99
            pg.rolcreaterole = False
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_UNPROVABLE")
            self.assertEqual(path.read_bytes(), before)
            self.assertTrue(any(params == ["nobody"] for sql, params in pg.queries if "rolcreaterole" in sql))
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(self, root)
            before = path.read_bytes()
            original = pg.query

            def deny_only_createrole(sql, params=None):
                if "rolcreaterole" in sql:
                    raise PermissionError("permission denied for table pg_roles")
                return original(sql, params)

            pg.query = deny_only_createrole
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg, dry_run=True)
            self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_UNPROVABLE")
            self.assertEqual(path.read_bytes(), before)
        with self.assertRaises(updater.UpdateError) as caught:
            updater.prove_createrole(None, "mega_admin")
        self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_UNPROVABLE")
        self.assertIn("SELECT rolcreaterole ", updater.ROLE_CREATEROLE_SQL)

    def test_dl137_present_createrole_allows_dry_run_without_writes(self):
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(self, root)
            before = path.read_bytes()
            result = updater.precheck_foundations(spec, root, docker, pg, dry_run=True)
            self.assertTrue(result["dry_run"])
            self.assertFalse(result["committed"])
            self.assertEqual(result["write_locks"], 0)
            self.assertEqual(path.read_bytes(), before)
            self.assertTrue(any("rolcreaterole" in sql and params == [spec["control_role"]] for sql, params in pg.queries))
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(self, root)
            result = updater.precheck_foundations(spec, root, docker, pg)
            self.assertTrue(result["committed"])
            queries = [params for sql, params in pg.queries if "rolcreaterole" in sql]
            self.assertGreaterEqual(len(queries), 2)
            self.assertTrue(all(params == [spec["control_role"]] for params in queries))
            self.assertIn("update", path.read_text(encoding="utf-8"))

    def test_dl137_empty_admin_map_and_lock_revocation_refuse(self):
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(self, root)
            before = path.read_bytes()
            spec["external_admin_urls"] = {}
            pg.rolcreaterole = False
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
            self.assertEqual(path.read_bytes(), before)
            self.assertNotIn("adopted_ops", path.read_text(encoding="utf-8"))
            self.assertEqual(lock_runs(docker), [])
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(self, root)
            before = path.read_bytes()
            original = mf.acquire_lock

            def revoke_after_lock(*args, **kwargs):
                handle = original(*args, **kwargs)
                pg.rolcreaterole = False
                return handle

            with mock.patch.object(mf, "acquire_lock", side_effect=revoke_after_lock):
                with self.assertRaises(updater.UpdateError) as caught:
                    updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_UNPROVABLE")
            self.assertEqual(path.read_bytes(), before)
            self.assertNotIn("adopted_ops", path.read_text(encoding="utf-8"))
            self.assertNotIn("mega2-lock-mega2", docker.authority)
        with tempfile.TemporaryDirectory() as root:
            path, spec, docker, pg = ready_world(self, root)
            before = path.read_bytes()
            spec["external_admin_urls"]["megaui"] = "postgresql://postgres@db.internal:5432/postgres"
            pg.rolcreaterole = False
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg, dry_run=True)
            self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
            self.assertEqual(path.read_bytes(), before)


class ShellEntryPointTests(unittest.TestCase):
    """`sh_40_ops.sh` keeps `update` wired into the updater module."""

    def test_dl21_update_entry_point_dispatches(self):
        sh = Path(__file__).resolve().parents[2] / "scripts" / "deploy_local" / "sh_40_ops.sh"
        checked = subprocess.run(["bash", str(sh), "update", "--check"], capture_output=True, text=True)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertIn("UPDATE_CHECK_READONLY", checked.stdout)
        self.assertIn("compose_status=", checked.stdout)
        self.assertNotIn("UPDATE_CHECK_NOT_YET_ENABLED", checked.stdout + checked.stderr)
        duplicate = subprocess.run(["bash", str(sh), "update", "--check", "--check"], capture_output=True, text=True)
        self.assertEqual(duplicate.returncode, 2, duplicate.stdout)
        self.assertIn("UNKNOWN_ARGUMENT", duplicate.stderr)
        plain = _isolated_update(["bash", str(sh), "update", "--dry-run"])
        self.assertTrue(updater.UPDATE_CLI_OPEN)
        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertIn("UPDATE_DRY_RUN_PREFLIGHT", plain.stdout)
        bundle = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        closed = _isolated_update([str(bundle), "--non-interactive", "update"])
        self.assertNotEqual(closed.returncode, 0)
        self.assertNotIn("UPDATE_NOT_YET_ENABLED", closed.stdout + closed.stderr)
        self.assertIn("UPDATE_PRECHECK_FAILED", closed.stdout + closed.stderr)
