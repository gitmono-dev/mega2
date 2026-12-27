"""DL-79: external PostgreSQL lock and per-DSN options."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qsl, unquote, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import updater


def _isolated_update(argv):
    with tempfile.TemporaryDirectory() as raw:
        home = Path(raw)
        os.chmod(home, 0o700)
        env = os.environ.copy()
        env.update({
            "HOME": str(home),
            "TMPDIR": str(home),
            "MEGA2_DEPLOY_DIR": str(home),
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


ENGINE = "postgresql://migrator@db.internal:5432/mega?application_name=engine&statement_timeout=5s"


def external_world(**overrides):
    overrides.setdefault("pg_topology", "external")
    overrides.setdefault("external_mega2_migrator_url", ENGINE)
    overrides.setdefault("mega2_schema_owner", "mega2_owner")
    return updater.open_world(**overrides)


class LockGuardDocker:
    def __init__(self, inner, pg, spec):
        self.inner = inner
        self.pg = pg
        self.spec = spec
        self.seen = []

    def run(self, argv=None, *extra):
        parts = list(argv or []) + list(extra)
        if parts and parts[0] == "run":
            held = updater.external_lock_held(self.pg, self.spec)
            writers = list(self.pg.writers)
            self.seen.append((held, writers, list(parts)))
            if not held:
                raise AssertionError("helper started before the external lock")
            if writers:
                raise AssertionError("managed writers remained at helper launch")
        return self.inner.run(argv, *extra)

    def __getattr__(self, name):
        return getattr(self.inner, name)


class Dl79Tests(unittest.TestCase):
    def _enter(self, **overrides):
        spec, docker, pg = external_world(**overrides)
        root = tempfile.TemporaryDirectory()
        guarded = LockGuardDocker(docker, pg, spec)
        result = updater.enter_stage_b(spec, root.name, guarded, pg)
        return spec, docker, pg, root, result, guarded

    def test_dl79_revoke_connect_on_managed_only(self):
        spec, _docker, pg, root, _result, _guard = self._enter(needs_website_db_init_change=True)
        self.addCleanup(root.cleanup)
        self.assertEqual(pg.revokes, spec["apply_order"])
        self.assertNotIn("B", pg.revokes)
        revoke_sql = [sql for sql, _params in pg.queries if "REVOKE CONNECT" in sql]
        self.assertTrue(revoke_sql)
        for sql in revoke_sql:
            self.assertTrue(sql.endswith('FROM PUBLIC, "mega_app"'), sql)
            self.assertNotIn('DATABASE "B"', sql)
        for db in spec["managed_dbs"]:
            self.assertFalse(pg.connect_privilege("mega_app", db))
            self.assertTrue(pg.connect_privilege("mega_admin", db))
            self.assertTrue(pg.connect_privilege("migrator", db))

    def test_dl79_control_and_migrator_stay_connected(self):
        spec, docker, pg, root, result, guarded = self._enter(needs_website_db_init_change=True)
        self.addCleanup(root.cleanup)
        self.assertTrue(pg.can_connect("mega_admin", "mega"))
        self.assertTrue(pg.can_connect("migrator", "mega"))
        self.assertFalse(pg.can_connect("mega_app", "mega"))
        self.assertTrue(any("pg_catalog.pg_stat_activity" in sql for sql, _params in pg.queries))
        self.assertEqual(spec["control_role"], "mega_admin")
        self.assertTrue(guarded.seen)
        self.assertTrue(all(item[0] for item in guarded.seen))
        self.assertEqual(updater.dsn_user(result["env"]["DATABASE_URL"]), "migrator")
        self.assertNotEqual(updater.dsn_user(result["env"]["DATABASE_URL"]), "mega_app")
        for argv in result["plan"]["helper_argvs"]:
            self.assertNotIn("none", argv)
            self.assertFalse(any(str(part).startswith("container:") for part in argv))
            self.assertIn("bridge", argv)
        self.assertNotIn("db.internal", " ".join(result["plan"]["helper_argv"]))
        self.assertIn("db.internal", result["env"]["DATABASE_URL"])

    def test_dl79_database_b_stays_writable(self):
        spec, _docker, pg, root, _result, _guard = self._enter(needs_website_db_init_change=True)
        self.addCleanup(root.cleanup)
        self.assertTrue(pg.can_connect("app", "B"))
        self.assertNotIn("B", pg.revoked)
        self.assertTrue(updater.prove_database_b_writable(pg, spec))
        self.assertEqual(set(pg.b_probes), {"B"})
        pg.b_after = "during"
        with self.assertRaises(updater.UpdateError) as kept:
            updater.prove_database_b_writable(pg, spec)
        self.assertIn("not reversible", kept.exception.message)
        pg.b_readonly = True
        with self.assertRaises(updater.UpdateError) as readonly:
            updater.prove_database_b_writable(pg, spec)
        self.assertIn("write failed", readonly.exception.message)

    def test_dl79_helper_env_has_no_global_pgoptions(self):
        spec = updater.base_spec(
            needs_mega2_migration=True,
            needs_website_db_init_change=True,
            pg_topology="external",
            external_mega2_migrator_url=ENGINE,
        )
        env = updater.helper_env(spec)
        self.assertNotIn("PGOPTIONS", env)
        for key in env:
            self.assertNotEqual(key, "PGOPTIONS")
        self.assertFalse(updater.admin_dsn_sets_role(env["DATABASE_ADMIN_URL"]))
        encoded = "postgresql://mega_admin@db.internal/postgres?options=-c%20role%3Dmega_app"
        spec["external_admin_urls"]["megaui"] = encoded
        with self.assertRaises(updater.UpdateError):
            updater.helper_env(spec)
        spec["external_admin_urls"]["megaui"] = (
            "postgresql://mega_admin@db.internal/postgres?application_name=myrole=demo"
        )
        ok = updater.helper_env(spec)
        self.assertIn("application_name=myrole%3Ddemo", ok["DATABASE_ADMIN_URL"])

    def test_dl79_options_query_preserves_original(self):
        spec = updater.base_spec(
            needs_website_db_init_change=True,
            pg_topology="external",
            business_dsn="postgresql://mega_app@db.internal:5432/mega?application_name=app",
            migrator_dsn="postgresql://migrator@db.internal:5432/mega?application_name=app&options=-c%20statement_timeout%3D5s",
        )
        env = updater.helper_env(spec)
        query = dict(parse_qsl(urlsplit(env["DATABASE_URL"]).query, keep_blank_values=True))
        self.assertEqual(query["application_name"], "app")
        self.assertIn("statement_timeout", unquote(query["options"]))
        self.assertIn("default_transaction_read_only=off", unquote(query["options"]))
        self.assertNotIn("+", env["DATABASE_URL"].split("options=", 1)[1])
        self.assertEqual(env["DATABASE_URL"].count("options="), 1)

    def test_dl79_mega_url_follows_migration_need(self):
        enabled = updater.helper_env(updater.base_spec(
            needs_mega2_migration=True,
            pg_topology="external",
            external_mega2_migrator_url=ENGINE,
            mega2_schema_owner="mega2_owner",
        ))
        disabled = updater.helper_env(updater.base_spec(
            needs_mega2_migration=False,
            needs_website_db_init_change=True,
            pg_topology="external",
        ))
        self.assertIn("MEGA_DATABASE__DB_URL", enabled)
        self.assertNotIn("MEGA_DATABASE__DB_URL", disabled)
        self.assertIn("application_name=engine", enabled["MEGA_DATABASE__DB_URL"])
        options = unquote(dict(parse_qsl(urlsplit(enabled["MEGA_DATABASE__DB_URL"]).query))["options"])
        self.assertIn("default_transaction_read_only=off", options)
        self.assertIn("role=mega2_owner", options)
        missing = updater.base_spec(needs_mega2_migration=True, pg_topology="external")
        with self.assertRaises(updater.UpdateError):
            updater.helper_env(missing)

    def test_dl79_admin_url_keeps_identity_and_password(self):
        spec = updater.base_spec(
            needs_website_db_init_change=True, pg_topology="external",
            helper_admin_dsn="postgresql://db_admin:s%40cret@db.internal:5432/postgres?sslmode=require",
        )
        url = urlsplit(updater.helper_env(spec)["DATABASE_ADMIN_URL"])
        self.assertEqual(url.netloc, "db_admin:s%40cret@db.internal:5432")
        self.assertEqual(url.path, "/postgres")
        query = dict(parse_qsl(url.query))
        self.assertEqual(query["sslmode"], "require")
        self.assertIn("default_transaction_read_only=off", query["options"])
        spec["helper_admin_dsn"] += "&options=-c%20role%3Dother"
        with self.assertRaises(updater.UpdateError) as caught:
            updater.helper_env(spec)
        self.assertIn("cannot set role", caught.exception.message)

    def test_dl79_configured_admin_reaches_the_helper(self):
        controller = "postgresql://mega_admin:c-pass@db.internal:5432/mega"
        env = {
            "MEGA2_UPDATE_PG_DSN": controller,
            "MEGA2_UPDATE_BUSINESS_DSN": "postgresql://mega_app:b@db.internal:5432/mega",
            "MEGA2_UPDATE_MEGAUI_DSN": "postgresql://web_app:u@db.internal:5432/megaui",
            "MEGA2_UPDATE_DB_INIT_ADMIN_DSN": "postgresql://db_init:i-pass@db.internal:5432/postgres",
        }
        for admin, expected in ((env["MEGA2_UPDATE_DB_INIT_ADMIN_DSN"], "db_init:i-pass@db.internal:5432"),
                                ("", "mega_admin:c-pass@db.internal:5432")):
            with tempfile.TemporaryDirectory() as root, mock.patch.dict(
                    os.environ, dict(env, MEGA2_UPDATE_DB_INIT_ADMIN_DSN=admin)):
                spec = updater.base_spec(needs_website_db_init_change=True, pg_topology="external")
                updater.apply_connections(spec, Path(root), updater.InMemoryDocker(), {"MEGA2_UPDATE_PG_DSN": controller})
                url = urlsplit(updater.helper_env(spec)["DATABASE_ADMIN_URL"])
                self.assertEqual((url.netloc, url.path), (expected, "/postgres"))
                # The argv-safe form still has no password.
                self.assertNotIn("pass", json.dumps(spec["external_admin_urls"]))

    def test_dl79_lock_held_until_commit(self):
        spec, _docker, pg, root, result, guarded = self._enter(needs_mega2_migration=True)
        self.addCleanup(root.cleanup)
        self.assertTrue(result["lock_held"])
        self.assertTrue(updater.external_lock_continuous(pg, spec, "stage_b_mutating"))
        self.assertEqual(pg.grants, [])
        self.assertFalse(pg.production_open)
        self.assertTrue(guarded.seen)
        self.assertEqual(result["events"], ["lock", "backup", "register", "run"])
        self.assertLess(result["events"].index("lock"), result["events"].index("run"))

    def test_dl79_lock_needs_every_managed_role_closed(self):
        spec, _docker, pg = external_world(managed_roles=["mega_app", "web_app"])
        pg.role_oids["web_app"] = 13
        updater.apply_external_stage_b_lock(pg, spec)
        self.assertTrue(updater.external_lock_held(pg, spec))
        pg.connected_roles = [*pg.connected_roles, "web_app"]
        self.assertFalse(updater.external_lock_held(pg, spec))

    def test_dl79_missing_migrator_connectivity_fails_closed(self):
        spec, docker, pg = external_world(needs_website_db_init_change=True)
        pg.connected_roles = ["mega_admin"]
        original = pg.connect_privilege

        def privilege(role, db):
            if role == "migrator":
                return False
            return original(role, db)

        pg.connect_privilege = privilege
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(updater.UpdateError) as caught:
                updater.enter_stage_b(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
            self.assertFalse(any(call and call[0] == "run" for call in docker.calls))
            self.assertIsNone(updater.load_fence(root))

    def test_dl79_cli_stays_closed(self):
        self.assertTrue(updater.UPDATE_CLI_OPEN)
        sh = Path(__file__).resolve().parents[2] / "scripts" / "deploy_local" / "sh_40_ops.sh"
        plain = _isolated_update(["bash", str(sh), "update"])
        self.assertNotEqual(plain.returncode, 0)
        self.assertNotIn("UPDATE_NOT_YET_ENABLED", plain.stdout + plain.stderr)
        self.assertIn("UPDATE_PRECHECK_FAILED", plain.stdout + plain.stderr)
        self.assertTrue(updater.UPDATE_CHECK_OPEN)


class ShellEntryPointTests(unittest.TestCase):
    """`sh_40_ops.sh` keeps `update` wired into the updater module."""

    def test_dl79_update_entry_point_dispatches(self):
        sh = Path(__file__).resolve().parents[2] / "scripts" / "deploy_local" / "sh_40_ops.sh"
        checked = subprocess.run(["bash", str(sh), "update", "--check"], capture_output=True, text=True)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertIn("UPDATE_CHECK_READONLY", checked.stdout)
        self.assertNotIn("UPDATE_CHECK_NOT_YET_ENABLED", checked.stdout + checked.stderr)
        self.assertTrue(updater.UPDATE_CLI_OPEN)
        closed = _isolated_update(["bash", str(sh), "update"])
        self.assertNotEqual(closed.returncode, 0, closed.stderr)
        self.assertNotIn("UPDATE_NOT_YET_ENABLED", closed.stdout + closed.stderr)
        self.assertIn("UPDATE_PRECHECK_FAILED", closed.stdout + closed.stderr)
        self.assertNotIn("UPDATE_DRY_RUN_PREFLIGHT", closed.stdout + closed.stderr)
