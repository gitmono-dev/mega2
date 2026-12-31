"""DL-48: Stage B helpers and the migration phase bit."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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


ENGINE = "postgresql://engine_migrator:e-pass@db.internal:5432/mega"


def engine_world(**overrides):
    if overrides.get("needs_mega2_migration"):
        # The engine migration never borrows the website login.
        overrides.setdefault("external_mega2_migrator_url", ENGINE)
    return updater.open_world(**overrides)


def installed_sql_world(**overrides):
    """A deployment whose own PostgreSQL service publishes a host port."""
    sql = updater.make_container("postgres")
    sql.update({
        "HostConfig": {"PortBindings": {"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": "15433"}]}},
        "NetworkSettings": {"Networks": {"mega2_default": {"Aliases": ["postgres"]}},
                            "Ports": {"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": "15433"}]}},
    })
    return engine_world(services=[updater.make_container("mega2"), sql], sql_service="postgres", **overrides)


def hold_external_lock(pg, spec):
    for db in spec["managed_dbs"]:
        pg.revoked.add(db)
        pg.datacl[db] = "revoked"


class FenceGuardDocker:
    """Record the fence at the moment of every helper launch."""

    def __init__(self, inner, root):
        self.inner = inner
        self.root = root
        self.launches = []

    def run(self, argv=None, *extra):
        parts = list(argv or []) + list(extra)
        if parts and parts[0] == "run":
            fence = updater.load_fence(self.root)
            self.launches.append(fence)
            if not fence or fence.get("subphase") != "stage_b_mutating":
                raise AssertionError("stage_b_mutating missing at helper launch")
            if not fence.get("stage_b_helpers"):
                raise AssertionError("stage_b_helpers missing at helper launch")
            if fence.get("website_db_init_completed") is not False:
                raise AssertionError("completion marker written before helpers finished")
        return self.inner.run(argv, *extra)

    def __getattr__(self, name):
        return getattr(self.inner, name)


class Dl48Tests(unittest.TestCase):
    def test_dl48_stage_b_persists_only_when_needed(self):
        rows = (
            (False, False),
            (True, False),
            (False, True),
            (True, True),
        )
        missing_when_needed = 0
        persisted_when_idle = 0
        for needs_m, needs_w in rows:
            spec, docker, pg = engine_world(
                needs_mega2_migration=needs_m,
                needs_website_db_init_change=needs_w,
            )
            with tempfile.TemporaryDirectory() as root:
                if needs_m or needs_w:
                    hold_external_lock(pg, spec)
                result = updater.enter_stage_b(spec, root, docker, pg)
                fence = updater.load_fence(root)
                if needs_m or needs_w:
                    if not result["persisted"] or (fence or {}).get("subphase") != "stage_b_mutating":
                        missing_when_needed += 1
                    self.assertTrue(result["persisted"])
                    self.assertEqual(fence["subphase"], "stage_b_mutating")
                    self.assertTrue(fence["stage_b_helpers"])
                else:
                    if result["persisted"] or (fence or {}).get("subphase") == "stage_b_mutating":
                        persisted_when_idle += 1
                    self.assertFalse(result["persisted"])
                    self.assertNotEqual((fence or {}).get("subphase"), "stage_b_mutating")
                    self.assertEqual(docker.calls, [])
        self.assertEqual(missing_when_needed + persisted_when_idle, 0)

    def test_dl48_helpers_registered_before_start(self):
        spec, docker, pg = engine_world(needs_mega2_migration=True, needs_website_db_init_change=True)
        hold_external_lock(pg, spec)
        with tempfile.TemporaryDirectory() as root:
            guarded = FenceGuardDocker(docker, root)
            result = updater.enter_stage_b(spec, root, guarded, pg)
            self.assertEqual(result["events"], ["backup", "register", "run"])
            self.assertEqual(set(guarded.launches[0]["stage_b_backup"]["databases"]), {"mega", "megaui"})
            self.assertIn("mega2-postgres:/var/lib/postgresql/data", result["plan"]["pg_argv"])
            self.assertGreaterEqual(len(guarded.launches), 2)
            self.assertEqual(guarded.launches[0]["stage_b_helpers"], result["plan"]["names"])
            fence = updater.load_fence(root)
            self.assertEqual(fence["stage_b_helpers"], result["plan"]["names"])
            self.assertEqual(docker.calls[0][0], "run")
            self.assertIn("-d", result["plan"]["pg_argv"])
            self.assertIn(result["plan"]["pg_name"], docker.containers)
            self.assertTrue(docker.containers[result["plan"]["pg_name"]]["running"])
            for name in result["plan"]["names"][1:]:
                self.assertIn(name, docker.containers)

    def test_dl48_builtin_server_opens_the_installed_pgdata(self):
        spec, docker, pg = engine_world(needs_website_db_init_change=True, pgdata="site_pgdata",
                                              pgdata_target="/var/lib/postgresql", pgdata_dir="/var/lib/postgresql/18/docker")
        with tempfile.TemporaryDirectory() as root:
            hold_external_lock(pg, spec)
            result = updater.enter_stage_b(spec, root, docker, pg)
            self.assertIn("site_pgdata:/var/lib/postgresql", result["plan"]["pg_argv"])
            env = (Path(root) / "stage-b-pg-tx001.env").read_text(encoding="utf-8")
            self.assertIn("PGDATA=/var/lib/postgresql/18/docker\n", env)
        for fault in ("no_pgdata", "restore_denied"):
            spec, docker, pg = engine_world(needs_website_db_init_change=True)
            if fault == "no_pgdata":
                spec["pgdata"] = None
            else:
                pg.restore_denied = True
            with tempfile.TemporaryDirectory() as root:
                hold_external_lock(pg, spec)
                with self.assertRaises(updater.UpdateError):
                    updater.enter_stage_b(spec, root, docker, pg)
                self.assertFalse(any(call and call[0] == "run" for call in docker.calls))
                self.assertFalse(updater.fence_path(root).exists())

    def test_dl48_builtin_topology_has_no_host_ports(self):
        spec, docker, pg = engine_world(needs_website_db_init_change=True)
        hold_external_lock(pg, spec)
        with tempfile.TemporaryDirectory() as root:
            result = updater.enter_stage_b(spec, root, docker, pg)
            plan = result["plan"]
            self.assertIn("none", plan["pg_argv"])
            self.assertIn("-d", plan["pg_argv"])
            self.assertIn("-v", plan["pg_argv"])
            self.assertIn("--env-file", plan["pg_argv"])
            self.assertIn("container:%s" % plan["pg_name"], plan["helper_argv"])
            self.assertEqual(plan["connect"], "127.0.0.1:5432")
            self.assertIn("127.0.0.1:5432", result["env"]["DATABASE_URL"])
            self.assertNotIn("db.internal", result["env"]["DATABASE_URL"])
            self.assertEqual(result["host_ports"], 0)
            self.assertEqual(updater.published_port_count([plan["pg_argv"]] + plan["helper_argvs"]), 0)
            self.assertNotIn("-p", plan["pg_argv"])
            self.assertNotIn("-p", plan["helper_argv"])
            self.assertTrue(any(call[:2] == ["exec", plan["pg_name"]] or call[:1] == ["exec"] for call in docker.calls))
            env_text = Path(root, "stage-b-helper-%s.env" % spec["tx_id"]).read_text(encoding="utf-8")
            self.assertIn("DATABASE_URL=", env_text)
            self.assertIn("127.0.0.1:5432", env_text)
            self.assertFalse(any("=" in part and part.startswith("DATABASE_") for part in plan["helper_argv"]))

    def test_dl48_database_url_injected_per_pending_item(self):
        website, docker_w, pg_w = engine_world(needs_website_db_init_change=True)
        mega, docker_m, pg_m = engine_world(needs_mega2_migration=True)
        hold_external_lock(pg_w, website)
        hold_external_lock(pg_m, mega)
        with tempfile.TemporaryDirectory() as root_w, tempfile.TemporaryDirectory() as root_m:
            web = updater.enter_stage_b(website, root_w, docker_w, pg_w)
            only_mega = updater.enter_stage_b(mega, root_m, docker_m, pg_m)
            self.assertIn("DATABASE_URL", web["env"])
            self.assertTrue(web["env"]["DATABASE_URL"].startswith("postgresql://"))
            self.assertIn("127.0.0.1:5432", web["env"]["DATABASE_URL"])
            self.assertNotIn("DATABASE_URL", only_mega["env"])
            self.assertIn("MEGA_DATABASE__DB_URL", only_mega["env"])
            self.assertIn("127.0.0.1:5432", only_mega["env"]["MEGA_DATABASE__DB_URL"])
            self.assertTrue(any(cmd[0] == "website" for cmd in web["commands"]))
            self.assertTrue(any(cmd[0] == "mega" and "migrate" in cmd[2] for cmd in only_mega["commands"]))

    def test_dl48_write_lock_held_after_stage_b(self):
        spec, docker, pg = engine_world(needs_website_db_init_change=True)
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(updater.UpdateError) as missing:
                updater.enter_stage_b(spec, root, docker, pg)
            self.assertEqual(missing.exception.code, "UPDATE_PRECHECK_FAILED")
            self.assertEqual(docker.calls, [])
            hold_external_lock(pg, spec)
            result = updater.enter_stage_b(spec, root, docker, pg)
            self.assertTrue(result["lock_held"])
            self.assertEqual(pg.grants, [])
            for db in spec["managed_dbs"]:
                self.assertIn(db, pg.revoked)
                self.assertFalse(pg.can_connect("mega_app", db))
            self.assertTrue(updater.external_lock_continuous(pg, spec, "stage_b_mutating"))

    def test_dl48_mega_url_admin_url_and_completion(self):
        spec, docker, pg = engine_world(needs_mega2_migration=True)
        hold_external_lock(pg, spec)
        with tempfile.TemporaryDirectory() as root:
            result = updater.enter_stage_b(spec, root, docker, pg)
            self.assertIn("MEGA_DATABASE__DB_URL", result["env"])
            self.assertIn("DATABASE_ADMIN_URL", result["env"])
            self.assertIn("127.0.0.1:5432", result["env"]["DATABASE_ADMIN_URL"])
            self.assertTrue(result["website_db_init_completed"])
            self.assertEqual(result["missing_injections"], 0)
            self.assertTrue(updater.load_fence(root)["website_db_init_completed"])
            counts = [
                0 if "MEGA_DATABASE__DB_URL" in result["env"] else 1,
                0 if "DATABASE_ADMIN_URL" in result["env"] else 1,
                0 if updater.load_fence(root)["website_db_init_completed"] else 1,
            ]
            self.assertEqual(sum(counts), 0)

    def test_dl48_failed_helper_does_not_mark_complete(self):
        spec, docker, pg = engine_world(needs_website_db_init_change=True)
        hold_external_lock(pg, spec)
        original = docker.run

        def fail_helper(argv=None, *extra):
            parts = list(argv or []) + list(extra)
            if parts and parts[0] == "run" and any(str(part).startswith("container:") for part in parts):
                docker.calls.append([str(part) for part in parts])
                return 1, "", "failed"
            return original(argv, *extra)

        docker.run = fail_helper
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(updater.UpdateError) as caught:
                updater.enter_stage_b(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
            fence = updater.load_fence(root)
            self.assertEqual(fence["subphase"], "stage_b_mutating")
            self.assertTrue(fence["stage_b_helpers"])
            self.assertIs(fence["website_db_init_completed"], False)
            self.assertEqual(pg.grants, [])

    def test_dl48_four_row_matrix_runs_required_work(self):
        cases = (
            (False, False, False, False, False),
            (True, False, False, True, True),
            (False, True, True, False, True),
            (True, True, True, True, True),
        )
        for needs_m, needs_w, want_db, want_mega, want_admin in cases:
            spec, docker, pg = engine_world(
                needs_mega2_migration=needs_m,
                needs_website_db_init_change=needs_w,
            )
            with tempfile.TemporaryDirectory() as root:
                if needs_m or needs_w:
                    hold_external_lock(pg, spec)
                result = updater.enter_stage_b(spec, root, docker, pg)
                self.assertEqual("DATABASE_URL" in result["env"], want_db)
                self.assertEqual("MEGA_DATABASE__DB_URL" in result["env"], want_mega)
                self.assertEqual("DATABASE_ADMIN_URL" in result["env"], want_admin)
                if needs_m or needs_w:
                    self.assertTrue(result["website_db_init_completed"])
                    self.assertTrue(any(call and call[0] == "run" for call in docker.calls))
                else:
                    self.assertFalse(result["persisted"])

    def test_dl48_website_engine_and_admin_keep_login_password_and_database(self):
        spec = updater.base_spec(
            needs_mega2_migration=True, needs_website_db_init_change=True,
            mega2_database="enginedb", megaui_database="webdb", mega2_schema_owner="engine_owner",
            migrator_dsn="postgresql://web_migrator:w-pass@postgres:5432/webdb?application_name=web",
            external_mega2_migrator_url="postgresql://engine_migrator:e-pass@postgres:5432/enginedb?application_name=engine",
            helper_admin_dsn="postgresql://db_admin:a-pass@postgres:5432/postgres",
        )
        env = updater.helper_env(spec)
        self.assertEqual(env["DATABASE_URL"],
                         "postgresql://web_migrator:w-pass@127.0.0.1:5432/webdb?application_name=web")
        self.assertEqual(env["MEGA_DATABASE__DB_URL"],
                         "postgresql://engine_migrator:e-pass@127.0.0.1:5432/enginedb?application_name=engine"
                         "&options=-c%20role%3Dengine_owner")
        self.assertEqual(env["DATABASE_ADMIN_URL"], "postgresql://db_admin:a-pass@127.0.0.1:5432/postgres")
        for change in (
            {"external_mega2_migrator_url": spec["migrator_dsn"]},
            {"migrator_dsn": spec["external_mega2_migrator_url"]},
            {"external_mega2_migrator_url": None},
        ):
            with self.assertRaises(updater.UpdateError) as caught:
                updater.helper_env(dict(spec, **change))
            self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")

    def test_dl48_connections_resolve_each_role_before_the_loopback_rewrite(self):
        docker = updater.InMemoryDocker()
        docker.containers["postgres"] = updater.make_container("postgres")
        values = {"MEGA2_UPDATE_PG_DSN": "postgresql://mega_admin:c-pass@127.0.0.1:15433/enginedb"}
        env = {
            **values,
            "MEGA2_UPDATE_BUSINESS_DSN": "postgresql://mega_app:b@postgres:5432/enginedb",
            "MEGA2_UPDATE_MEGAUI_DSN": "postgresql://web_app:u@postgres:5432/webdb",
            "MEGA2_UPDATE_MIGRATOR_DSN": "postgresql://web_migrator:w@postgres:5432/webdb",
            "MEGA2_UPDATE_MEGA2_MIGRATOR_DSN": "postgresql://engine_migrator:e@postgres:5432/enginedb",
        }
        with tempfile.TemporaryDirectory() as root, mock.patch.dict(os.environ, env):
            spec = updater.base_spec(needs_mega2_migration=True, needs_website_db_init_change=True)
            updater.apply_connections(spec, Path(root), docker, values)
            built = updater.helper_env(spec)
            self.assertEqual(built["DATABASE_URL"], "postgresql://web_migrator:w@127.0.0.1:5432/webdb")
            self.assertEqual(built["MEGA_DATABASE__DB_URL"], "postgresql://engine_migrator:e@127.0.0.1:5432/enginedb")
            self.assertEqual(built["DATABASE_ADMIN_URL"], "postgresql://mega_admin:c-pass@127.0.0.1:5432/postgres")
            # Without a website migrator the controller migrates the website database, not its own.
            os.environ["MEGA2_UPDATE_MIGRATOR_DSN"] = env["MEGA2_UPDATE_MEGAUI_DSN"]
            updater.apply_connections(spec, Path(root), docker, values)
            self.assertEqual(updater.helper_env(spec)["DATABASE_URL"],
                             "postgresql://mega_admin:c-pass@127.0.0.1:5432/webdb")
            os.environ["MEGA2_UPDATE_MEGA2_MIGRATOR_DSN"] = "postgresql://engine_migrator:e@postgres:5432/webdb"
            with self.assertRaises(updater.UpdateError):
                updater.apply_connections(spec, Path(root), docker, values)

    def test_dl48_installed_server_stays_unpublished_through_stage_b(self):
        spec, docker, pg = installed_sql_world(needs_website_db_init_change=True)
        hold_external_lock(pg, spec)
        fence = updater.new_fence(spec)
        with tempfile.TemporaryDirectory() as root:
            self.assertEqual(updater.published_endpoints(docker), ["postgres:15433->5432/tcp"])
            # A published port is measured on the engine, so an open one stops Stage B.
            with self.assertRaises(updater.UpdateError) as open_port:
                updater.enter_stage_b(spec, root, docker, pg)
            self.assertIn("published port", open_port.exception.message)
            self.assertFalse(any(call[0] in ("run", "stop") for call in docker.calls))
            updater.isolate_sql_service(spec, root, docker, fence)
            seen = []
            original = docker.run

            def watched(argv=None, *extra):
                result = original(argv, *extra)
                seen.append(updater.published_endpoints(docker))
                return result

            docker.run = watched
            result = updater.enter_stage_b(spec, root, docker, pg)
            docker.run = original
            self.assertEqual(result["host_ports"], 0)
            self.assertTrue(docker.containers["postgres"]["running"])
            self.assertGreater(len(seen), 3)
            self.assertEqual([item for item in seen if item], [])
            updater.restore_sql_route(spec, updater.load_fence(root), docker, pg)
            updater.restore_sql_route(spec, updater.load_fence(root), docker, pg)
            self.assertEqual(updater.published_endpoints(docker), ["postgres:15433->5432/tcp"])
            self.assertEqual(docker.containers["postgres"]["NetworkSettings"]["Networks"],
                             {"mega2_default": {"Aliases": ["postgres"]}})

    def test_dl48_cli_stays_closed(self):
        self.assertTrue(updater.UPDATE_CLI_OPEN)
        sh = Path(__file__).resolve().parents[2] / "scripts" / "deploy_local" / "sh_40_ops.sh"
        plain = _isolated_update(["bash", str(sh), "update"])
        self.assertNotEqual(plain.returncode, 0)
        self.assertNotIn("UPDATE_NOT_YET_ENABLED", plain.stdout + plain.stderr)
        self.assertIn("UPDATE_PRECHECK_FAILED", plain.stdout + plain.stderr)
        self.assertTrue(updater.UPDATE_CLI_OPEN)
        self.assertNotIn("UPDATE_DRY_RUN_PREFLIGHT", plain.stdout + plain.stderr)


class ShellEntryPointTests(unittest.TestCase):
    """`sh_40_ops.sh` keeps `update` wired into the updater module."""

    def test_dl48_update_entry_point_dispatches(self):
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
