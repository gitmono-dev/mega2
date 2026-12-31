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

    def test_dl79_public_dsn_preserves_ipv6_brackets_and_loopback_detection(self):
        dsn = "postgresql://user:s%40cret@[::1]:5432/db?sslmode=require"
        public, password = updater._public_dsn(dsn)
        self.assertEqual(public, "postgresql://user@[::1]:5432/db?sslmode=require")
        self.assertEqual(password, "s@cret")
        parsed = urlsplit(public)
        self.assertEqual((parsed.hostname, parsed.port), ("::1", 5432))
        self.assertTrue(updater._host_loopback(public))

        no_user_public, no_user_pw = updater._public_dsn("postgresql://[::1]/db")
        self.assertEqual((no_user_public, no_user_pw), ("postgresql://[::1]/db", ""))
        self.assertEqual(urlsplit(no_user_public).hostname, "::1")
        self.assertTrue(updater._host_loopback(no_user_public))

        non_loop_public, non_loop_pw = updater._public_dsn("postgresql://user:pw@[2001:db8::1]:5432/db")
        self.assertEqual((non_loop_public, non_loop_pw), ("postgresql://user@[2001:db8::1]:5432/db", "pw"))
        self.assertEqual(urlsplit(non_loop_public).hostname, "2001:db8::1")
        self.assertFalse(updater._host_loopback(non_loop_public))

        self.assertEqual(
            updater._admin_urls("postgresql://user:pw@[::1]:5432/mega"),
            {
                "storage-only": "postgresql://user@[::1]:5432/postgres",
                "megaui": "postgresql://user@[::1]:5432/postgres",
            },
        )
        self.assertEqual(updater._container_dsn(public, host_network=True), public)
        self.assertEqual(
            updater._container_dsn(public, host_network=False),
            "postgresql://user@host.docker.internal:5432/db?sslmode=require",
        )

    def test_dl79_cli_pg_ipv6_loopback_host_network_and_bridge_paths(self):
        dsn = "postgresql://mega_admin:s%40cret@[::1]:5432/mega"
        public, password = updater._public_dsn(dsn)
        self.assertEqual((public, password), ("postgresql://mega_admin@[::1]:5432/mega", "s@cret"))
        spec = {"pg_image": "postgres:16"}

        def _make_cli_pg():
            with mock.patch.object(updater._CliPg, "_ensure_psql_client"), \
                    mock.patch.object(updater._CliPg, "_wait_ready"), \
                    mock.patch.object(updater._CliPg, "refresh_state"):
                return updater._CliPg(dsn, spec=spec)

        with mock.patch.object(updater.sys, "platform", "linux"), \
                mock.patch.object(updater.shutil, "which", return_value=None):
            seen_host = []

            def _fake_docker_ok(argv, **kwargs):
                seen_host.append(list(argv))
                return 0, "", ""

            pg_host = _make_cli_pg()
            with mock.patch.object(updater, "_docker", side_effect=_fake_docker_ok):
                self.assertTrue(pg_host._use_host_network(public))
                self.assertEqual(pg_host._tools_dsn(public), "postgresql://mega_admin@[::1]:5432/mega")
                self.assertEqual(pg_host.tool_dsn("mega"), ("postgresql://mega_admin@[::1]:5432/mega", "s@cret"))
                cmd_host, env_host = pg_host._client_command(dsn)
            self.assertEqual(len(seen_host), 1)
            self.assertIn("--network", seen_host[0])
            self.assertIn("host", seen_host[0])
            self.assertEqual(seen_host[0][-7:], ["pg_isready", "-t", "2", "-h", "::1", "-p", "5432"])
            self.assertIn("--network", cmd_host)
            self.assertIn("host", cmd_host)
            self.assertIn("postgresql://mega_admin@[::1]:5432/mega", cmd_host)
            self.assertEqual(env_host.get("PGPASSWORD"), "s@cret")

            seen_bridge = []

            def _fake_docker_fail(argv, **kwargs):
                seen_bridge.append(list(argv))
                return 1, "", "no route"

            pg_bridge = _make_cli_pg()
            with mock.patch.object(updater, "_docker", side_effect=_fake_docker_fail):
                self.assertFalse(pg_bridge._use_host_network(public))
                self.assertEqual(
                    pg_bridge._tools_dsn(public),
                    "postgresql://mega_admin@host.docker.internal:5432/mega",
                )
                self.assertEqual(
                    pg_bridge.tool_dsn("mega"),
                    ("postgresql://mega_admin@host.docker.internal:5432/mega", "s@cret"),
                )
                cmd_bridge, env_bridge = pg_bridge._client_command(dsn)
            self.assertEqual(len(seen_bridge), 1)
            self.assertNotIn("--network", cmd_bridge)
            self.assertNotIn("host", cmd_bridge)
            self.assertIn("postgresql://mega_admin@host.docker.internal:5432/mega", cmd_bridge)
            self.assertEqual(env_bridge.get("PGPASSWORD"), "s@cret")

        class _StageBCliPg(updater.InMemoryPg, updater._CliPg):
            postgres_acl = "{=c/postgres}"

            def __init__(self, pg_dsn, pg_spec, template_pg):
                updater.InMemoryPg.__init__(self)
                self.__dict__.update(template_pg.__dict__)
                self.dsn = pg_dsn
                self.spec = pg_spec
                self._inside = None
                self._host_net = None

            def use(self, db, role=None):
                self.current_db = db
                self.query_database = db
                if role:
                    self.current_role = role

        ipv6_engine = "postgresql://migrator:s%40cret@[::1]:5432/mega?application_name=engine&statement_timeout=5s"
        ipv6_admin = "postgresql://mega_admin:s%40cret@[::1]:5432/postgres"
        for probe_rc, expected_net, expected_hostport in (
            (0, "host", "[::1]:5432"),
            (1, "bridge", "host.docker.internal:5432"),
        ):
            sb_spec, sb_docker, sb_pg = external_world(
                needs_mega2_migration=True,
                external_mega2_migrator_url=ipv6_engine,
                helper_admin_dsn=ipv6_admin,
                pg_image="postgres:16",
            )
            cli_pg = _StageBCliPg(dsn, sb_spec, sb_pg)
            with tempfile.TemporaryDirectory() as root, \
                    mock.patch.object(updater.sys, "platform", "linux"), \
                    mock.patch.object(updater, "_docker", return_value=(probe_rc, "", "")):
                result = updater.enter_stage_b(sb_spec, root, LockGuardDocker(sb_docker, cli_pg, sb_spec), cli_pg)
            for argv in result["plan"]["helper_argvs"]:
                idx = argv.index("--network")
                self.assertEqual(argv[idx + 1], expected_net)
            self.assertIn(expected_hostport, result["env"]["MEGA_DATABASE__DB_URL"])
            self.assertIn(expected_hostport, result["env"]["DATABASE_ADMIN_URL"])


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
