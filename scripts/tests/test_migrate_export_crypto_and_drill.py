"""Wave 5D Part 2: DL-66 external PG frozen probes."""
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parents[1]
_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_SCRIPTS))
from deploy_local.py import migrator as mg


IDENTITY = {
    "server_addr": "local",
    "server_port": 5432,
    "started_at": "2026-12-01 00:00:00",
}


class SqlStateError(Exception):
    def __init__(self, sqlstate, message, *, after_login=False):
        super().__init__(message)
        self.sqlstate = sqlstate
        self.after_login = after_login


class StepClock:
    def __init__(self):
        self.now = 0

    def __call__(self):
        self.now += 1
        return self.now


class SleepClock:
    """Advances only when the probe helper sleeps out the statistics window."""

    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += float(seconds)


class StalledClock:
    def __call__(self):
        return 0.0

    def sleep(self, seconds):
        return None


def stats_row(database, inserted=0, updated=0, deleted=0, reset="2026-12-01 00:00:00"):
    return {
        "datname": database,
        "tup_inserted": inserted,
        "tup_updated": updated,
        "tup_deleted": deleted,
        "stats_reset": reset,
    }


class D66FakeStatsPg:
    """Managed-instance fake. Role rows follow the SQL projection."""

    def __init__(
        self,
        managed_dbs,
        *,
        deltas=None,
        reset_databases=(),
        prepared_rows=(),
        prepared_when="always",
        role_super=False,
        role_connect=False,
        role_rows="projected",
        views_on_instance=None,
        identity=None,
    ):
        self.managed_dbs = list(managed_dbs)
        self.deltas = dict(deltas or {})
        self.reset_databases = set(reset_databases)
        self.prepared_rows = list(prepared_rows)
        self.prepared_when = prepared_when
        self.role_super = role_super
        self.role_connect = role_connect
        self.role_rows = role_rows
        self.views_on_instance = (
            "views" in self.managed_dbs if views_on_instance is None else bool(views_on_instance)
        )
        self.identity = dict(identity or IDENTITY)
        self.queries = []
        self.executed = []
        self.sample_calls = 0
        self.prepared_calls = 0
        self.sessions = []
        self.next_pid = 100

    def query(self, sql, params=()):
        self.queries.append((sql, tuple(params)))
        if "pg_stat_clear_snapshot" in sql:
            return [{"pg_stat_clear_snapshot": True}]
        if "FROM pg_prepared_xacts" in sql:
            self.prepared_calls += 1
            if self.prepared_when == "tail" and self.prepared_calls == 1:
                return []
            if self.prepared_when == "start" and self.prepared_calls > 1:
                return []
            return list(self.prepared_rows)
        if "FROM pg_stat_database" in sql:
            self.sample_calls += 1
            advanced = self.sample_calls > 1
            rows = []
            for database in self.managed_dbs:
                delta = self.deltas.get(database, (0, 0, 0)) if advanced else (0, 0, 0)
                reset = (
                    "2026-12-02 00:00:00"
                    if advanced and database in self.reset_databases
                    else "2026-12-01 00:00:00"
                )
                rows.append(stats_row(database, delta[0], delta[1], delta[2], reset))
            return rows
        if "has_database_privilege" in sql:
            return self._role_rows(sql, params)
        if "inet_server_addr" in sql or "pg_postmaster_start_time" in sql:
            return [dict(self.identity)]
        if "FROM pg_database" in sql and params and params[0] == "views":
            return [{"datname": "views"}] if self.views_on_instance else []
        return []

    def _role_rows(self, sql, params):
        if self.role_rows == "missing":
            return []
        select_list = sql.split("FROM", 1)[0].replace(
            "has_database_privilege(r.rolname, d.datname, 'CONNECT')", ""
        )
        roles, databases = params[0], params[1]
        rows = []
        for role in roles:
            for database in databases:
                row = {}
                if "rolname" in select_list:
                    row["rolname"] = role
                if "datname" in select_list:
                    row["datname"] = database
                if "rolsuper" in select_list:
                    row["rolsuper"] = self.role_super
                if "can_connect" in select_list or "has_database_privilege" in select_list:
                    row["can_connect"] = self.role_connect
                rows.append(row)
        return rows

    def connect_database(self, name):
        parent = self
        self.next_pid += 1
        pid = self.next_pid

        class Session:
            def __init__(self):
                self.closed = False
                self.name = name
                self.pid = pid

            def query(self, sql, params=()):
                if "current_database" in sql:
                    return [{"db": name}]
                if "pg_backend_pid" in sql:
                    return [{"pid": pid}]
                if "inet_server_addr" in sql or "pg_postmaster_start_time" in sql:
                    return [dict(parent.identity)]
                return parent.query(sql, params)

            def execute(self, sql, params=()):
                return parent.execute(sql, params)

            def close(self):
                self.closed = True

        session = Session()
        self.sessions.append(session)
        return session

    def execute(self, sql, params=()):
        self.executed.append((sql, tuple(params)))
        if "INSERT INTO" in sql or "CREATE TEMP TABLE" in sql:
            raise SqlStateError("25006", "cannot execute in a read-only transaction")
        return 1


class UnrelatedPg:
    """A live database `B`. Each construction is a fresh backend."""

    _next_pid = 500

    def __init__(self, name="unrelated", *, identity=None, lose_write=False, create_fails=False):
        UnrelatedPg._next_pid += 1
        self.name = name
        self.identity = dict(identity or IDENTITY)
        self.lose_write = lose_write
        self.create_fails = create_fails
        self.pid = UnrelatedPg._next_pid
        self.temp = {}
        self.permanent = {}
        self.queries = []
        self.executed = []
        self.closed = False

    def query(self, sql, params=()):
        self.queries.append((sql, tuple(params)))
        if "current_database" in sql:
            return [{"db": self.name}]
        if "pg_backend_pid" in sql:
            return [{"pid": self.pid}]
        if "inet_server_addr" in sql or "pg_postmaster_start_time" in sql:
            return [dict(self.identity)]
        if "pg_database" in sql:
            return [{"datname": params[0]}] if params and params[0] == self.name else []
        if sql.startswith("SELECT 1 AS live"):
            return [{"live": 1}]
        if "pg_temp.mega2_freeze_live" in sql and sql.startswith("SELECT"):
            if self.lose_write:
                return []
            return [{"token": token} for token in self.temp.get("mega2_freeze_live", [])]
        return []

    def execute(self, sql, params=()):
        self.executed.append((sql, tuple(params)))
        if sql.startswith("DROP TABLE") and "pg_temp.mega2_freeze_live" in sql:
            self.temp.pop("mega2_freeze_live", None)
            return 1
        if sql.startswith("DROP TABLE") and "mega2_freeze_live" in sql:
            self.temp.pop("mega2_freeze_live", None)
            self.permanent.pop("mega2_freeze_live", None)
            return 1
        if "CREATE TEMP TABLE" in sql and "mega2_freeze_live" in sql:
            if self.create_fails:
                raise SqlStateError("42501", "permission denied to create temporary tables")
            self.temp["mega2_freeze_live"] = []
            return 1
        if "INSERT INTO" in sql and "mega2_freeze_live" in sql:
            self.temp.setdefault("mega2_freeze_live", []).append(params[0])
            return 1
        raise AssertionError("unexpected SQL on the unrelated database: %s" % sql)

    def close(self):
        self.closed = True


class FreshUnrelatedFactory:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.sessions = []

    def __call__(self):
        session = UnrelatedPg(**self.kwargs)
        self.sessions.append(session)
        return session


def refuse_business(role, database):
    raise SqlStateError("42501", "permission denied for database")


def probe_kwargs(pg, unrelated, **overrides):
    payload = {
        "pg": pg,
        "managed_dbs": tuple(pg.managed_dbs),
        "managed_roles": ("mega2_app", "views_app") if "views" in pg.managed_dbs else ("mega2_app",),
        "unrelated_db": "unrelated",
        "unrelated_connect": unrelated if callable(unrelated) else (lambda: unrelated),
        "business_connect": refuse_business,
        "business_dsn_role": "mega2_app",
        "clock": StepClock(),
    }
    payload.update(overrides)
    return payload


class D66ExternalProbeTests(unittest.TestCase):
    def test_dl66_frozen_probes_quiescent_managed_databases(self):
        pg = D66FakeStatsPg(("mega2", "views"))
        factory = FreshUnrelatedFactory()
        refused_calls = []

        def business_connect(role, database):
            refused_calls.append((role, database))
            raise SqlStateError("42501", "permission denied for database")

        report = mg.external_pg_freeze_probes(**probe_kwargs(
            pg, factory, business_connect=business_connect,
        ))
        self.assertEqual(report["quiescence"]["tup_delta"], 0)
        self.assertEqual(report["quiescence"]["stats_reset_changed"], 0)
        self.assertEqual(report["quiescence"]["databases"], ["mega2", "views"])
        self.assertEqual(report["prepared_xacts"]["prepared_xacts"], 0)
        self.assertEqual(report["prepared_xacts_tail"]["prepared_xacts"], 0)
        self.assertEqual(report["roles"]["superuser_true"], 0)
        self.assertEqual(report["roles"]["connect_true"], 0)
        self.assertEqual(report["unrelated_database"]["read"], True)
        self.assertEqual(report["unrelated_database"]["write"], True)
        self.assertEqual(report["unrelated_database_tail"]["write"], True)
        self.assertEqual(report["readonly_channel"]["insert_success"], 0)
        self.assertEqual(report["readonly_channel"]["create_temp_success"], 0)
        self.assertEqual(sorted(refused_calls), [("mega2_app", "mega2"), ("mega2_app", "views")])
        self.assertTrue(pg.sessions)
        self.assertTrue(all(session.closed for session in pg.sessions))
        self.assertEqual(len(factory.sessions), 2)
        self.assertTrue(all(session.closed for session in factory.sessions))
        self.assertNotEqual(factory.sessions[0].pid, factory.sessions[1].pid)
        self.assertTrue(any("pg_stat_clear_snapshot" in sql for sql, _params in pg.queries))
        role_sql = [sql for sql, _params in pg.queries if "has_database_privilege" in sql][0]
        self.assertIn("d.datname", role_sql)

    def test_dl66_real_clock_window_advances_only_through_sleep(self):
        pg = D66FakeStatsPg(("mega2", "views"))
        clock = SleepClock()
        report = mg.external_pg_freeze_probes(**probe_kwargs(
            pg, FreshUnrelatedFactory(), clock=clock, sleep=clock.sleep,
        ))
        self.assertEqual(report["quiescence"]["tup_delta"], 0)
        self.assertGreaterEqual(sum(clock.sleeps), 1)
        self.assertGreaterEqual(clock.now, 1)

    def test_dl66_stalled_clock_cannot_prove_the_window(self):
        pg = D66FakeStatsPg(("mega2", "views"))
        clock = StalledClock()
        with self.assertRaises(mg.MigrateError) as caught:
            mg.external_pg_freeze_probes(**probe_kwargs(
                pg, FreshUnrelatedFactory(), clock=clock, sleep=clock.sleep,
            ))
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_STATS_WINDOW_UNPROVEN")

    def test_dl66_each_tup_field_and_views_alone_are_refused(self):
        cases = (
            {"mega2": (4, 0, 0)},
            {"mega2": (0, 5, 0)},
            {"mega2": (0, 0, 6)},
            {"views": (1, 0, 0)},
        )
        for deltas in cases:
            pg = D66FakeStatsPg(("mega2", "views"), deltas=deltas)
            with self.assertRaises(mg.MigrateError) as caught:
                mg.external_pg_freeze_probes(**probe_kwargs(pg, FreshUnrelatedFactory()))
            self.assertEqual(caught.exception.code, "EXTERNAL_PG_FREEZE_ACTIVITY")
        pg_reset = D66FakeStatsPg(("mega2", "views"), reset_databases=("views",))
        with self.assertRaises(mg.MigrateError) as caught_reset:
            mg.external_pg_freeze_probes(**probe_kwargs(pg_reset, FreshUnrelatedFactory()))
        self.assertEqual(caught_reset.exception.code, "EXTERNAL_PG_FREEZE_ACTIVITY")

    def test_dl66_omitted_views_is_refused_when_the_catalog_has_views(self):
        pg = D66FakeStatsPg(("mega2",), views_on_instance=True)
        with self.assertRaises(mg.MigrateError) as caught:
            mg.external_pg_freeze_probes(**probe_kwargs(pg, FreshUnrelatedFactory()))
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_STATS_MISSING")

    def test_dl66_prepared_xacts_present_refusal_code(self):
        pg = D66FakeStatsPg(("mega2",), prepared_rows=[{"gid": "gx-1", "database": "mega2"}])
        with self.assertRaises(mg.MigrateError) as caught:
            mg.assert_no_frozen_prepared_xacts(pg, ("mega2", "views"))
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_PREPARED_XACTS_PRESENT")

    def test_dl66_orchestrator_refuses_prepared_xacts_at_start_and_tail(self):
        start = D66FakeStatsPg(
            ("mega2", "views"),
            prepared_rows=[{"gid": "gx-start", "database": "views"}],
            prepared_when="start",
        )
        with self.assertRaises(mg.MigrateError) as caught_start:
            mg.external_pg_freeze_probes(**probe_kwargs(start, FreshUnrelatedFactory()))
        self.assertEqual(caught_start.exception.code, "EXTERNAL_PG_PREPARED_XACTS_PRESENT")
        tail = D66FakeStatsPg(
            ("mega2", "views"),
            prepared_rows=[{"gid": "gx-tail", "database": "mega2"}],
            prepared_when="tail",
        )
        with self.assertRaises(mg.MigrateError) as caught_tail:
            mg.external_pg_freeze_probes(**probe_kwargs(tail, FreshUnrelatedFactory()))
        self.assertEqual(caught_tail.exception.code, "EXTERNAL_PG_PREPARED_XACTS_PRESENT")
        self.assertGreaterEqual(tail.prepared_calls, 2)

    def test_dl66_business_dsn_still_connecting_is_refused(self):
        def business_connect(role, database):
            class Handle:
                def close(self):
                    return None

            return Handle()

        with self.assertRaises(mg.MigrateError) as caught:
            mg.probe_business_dsn_revoke_refusal(
                business_connect, "mega2_app", ("mega2",), managed_roles=("mega2_app",),
            )
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_REVOKE_CONNECT_NOT_PROVEN")

    def test_dl66_business_dsn_rejects_foreign_role_and_non_revoke_sqlstate(self):
        with self.assertRaises(mg.MigrateError) as caught_role:
            mg.probe_business_dsn_revoke_refusal(
                refuse_business, "other", ("mega2", "views"), managed_roles=("mega2_app",),
            )
        self.assertEqual(caught_role.exception.code, "EXTERNAL_PG_REVOKE_CONNECT_NOT_PROVEN")

        def timeout_connect(role, database):
            raise SqlStateError("08006", "connection failure")

        with self.assertRaises(mg.MigrateError) as caught_state:
            mg.probe_business_dsn_revoke_refusal(
                timeout_connect, "mega2_app", ("mega2",), managed_roles=("mega2_app",),
            )
        self.assertEqual(caught_state.exception.code, "EXTERNAL_PG_REVOKE_CONNECT_NOT_PROVEN")

        def post_login(role, database):
            raise SqlStateError("42501", "permission denied after login", after_login=True)

        with self.assertRaises(mg.MigrateError) as caught_login:
            mg.probe_business_dsn_revoke_refusal(
                post_login, "mega2_app", ("mega2",), managed_roles=("mega2_app",),
            )
        self.assertEqual(caught_login.exception.code, "EXTERNAL_PG_REVOKE_CONNECT_NOT_PROVEN")

        seen = []

        def second_database_opens(role, database):
            seen.append(database)
            if database == "views":
                class Handle:
                    def close(self):
                        return None
                return Handle()
            raise SqlStateError("42501", "permission denied for database")

        with self.assertRaises(mg.MigrateError) as caught_second:
            mg.probe_business_dsn_revoke_refusal(
                second_database_opens, "mega2_app", ("mega2", "views"), managed_roles=("mega2_app",),
            )
        self.assertEqual(caught_second.exception.code, "EXTERNAL_PG_REVOKE_CONNECT_NOT_PROVEN")
        self.assertEqual(seen, ["mega2", "views"])

    def test_dl66_readonly_channel_that_accepts_writes_is_refused(self):
        pg = D66FakeStatsPg(("mega2",))

        def connect(database):
            class Session:
                def query(self, sql, params=()):
                    return [{"db": database}]

                def execute(self, sql, params=()):
                    return 1

                def close(self):
                    return None

            return Session()

        with self.assertRaises(mg.MigrateError) as caught:
            mg.probe_readonly_transaction_channel(pg, ("mega2",), connect=connect)
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_READONLY_CHANNEL_WRITABLE")

    def test_dl66_readonly_channel_that_accepts_only_temp_ddl_is_refused(self):
        pg = D66FakeStatsPg(("mega2",))

        def connect(database):
            class Session:
                def query(self, sql, params=()):
                    return [{"db": database}]

                def execute(self, sql, params=()):
                    if sql.startswith("BEGIN") or sql.startswith("ROLLBACK"):
                        return 1
                    if "INSERT INTO" in sql:
                        raise SqlStateError("25006", "cannot execute in a read-only transaction")
                    return 1

                def close(self):
                    return None

            return Session()

        with self.assertRaises(mg.MigrateError) as caught:
            mg.probe_readonly_transaction_channel(pg, ("mega2",), connect=connect)
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_READONLY_CHANNEL_WRITABLE")

    def test_dl66_managed_role_superuser_or_connect_is_refused(self):
        pg = D66FakeStatsPg(("mega2",), role_super=True, role_connect=False)
        with self.assertRaises(mg.MigrateError) as caught:
            mg.probe_managed_role_attributes(pg, ("mega2",), ("mega2_app",))
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_ROLE_ATTRIBUTES")
        pg_connect = D66FakeStatsPg(("mega2",), role_super=False, role_connect=True)
        with self.assertRaises(mg.MigrateError) as caught_connect:
            mg.probe_managed_role_attributes(pg_connect, ("mega2",), ("mega2_app",))
        self.assertEqual(caught_connect.exception.code, "EXTERNAL_PG_ROLE_ATTRIBUTES")

    def test_dl66_missing_role_rows_are_refused(self):
        pg = D66FakeStatsPg(("mega2", "views"), role_rows="missing")
        with self.assertRaises(mg.MigrateError) as caught:
            mg.probe_managed_role_attributes(pg, ("mega2", "views"), ("mega2_app", "views_app"))
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_ROLE_ATTRIBUTES")

    def test_dl66_role_query_without_datname_cannot_satisfy_the_pairs(self):
        pg = D66FakeStatsPg(("mega2",))
        original = mg.MANAGED_ROLE_ATTRIBUTE_SQL
        mg.MANAGED_ROLE_ATTRIBUTE_SQL = (
            "SELECT r.rolname, r.rolsuper, "
            "has_database_privilege(r.rolname, d.datname, 'CONNECT') AS can_connect "
            "FROM pg_roles r CROSS JOIN pg_database d "
            "WHERE r.rolname = ANY(%s) AND d.datname = ANY(%s)"
        )
        try:
            with self.assertRaises(mg.MigrateError) as caught:
                mg.probe_managed_role_attributes(pg, ("mega2",), ("mega2_app",))
            self.assertEqual(caught.exception.code, "EXTERNAL_PG_ROLE_ATTRIBUTES")
        finally:
            mg.MANAGED_ROLE_ATTRIBUTE_SQL = original

    def test_dl66_unrelated_database_must_keep_real_reads_and_writes(self):
        factory = FreshUnrelatedFactory()
        result = mg.probe_unrelated_database_rw(factory, "unrelated", ("mega2",))
        self.assertEqual(result["database"], "unrelated")
        self.assertTrue(result["read"])
        self.assertTrue(result["write"])
        self.assertTrue(factory.sessions[0].closed)
        self.assertNotIn("mega2_freeze_live", factory.sessions[0].temp)
        other = UnrelatedPg("other")
        with self.assertRaises(mg.MigrateError) as caught:
            mg.probe_unrelated_database_rw(lambda: other, "unrelated", ("mega2",))
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_UNRELATED_DB_READ_FAILED")
        self.assertTrue(other.closed)

    def test_dl66_unrelated_lost_write_managed_name_and_failed_create(self):
        lost = FreshUnrelatedFactory(lose_write=True)
        with self.assertRaises(mg.MigrateError) as caught_lost:
            mg.probe_unrelated_database_rw(lost, "unrelated", ("mega2",))
        self.assertEqual(caught_lost.exception.code, "EXTERNAL_PG_UNRELATED_DB_WRITE_FAILED")

        with self.assertRaises(mg.MigrateError) as caught_managed:
            mg.probe_unrelated_database_rw(FreshUnrelatedFactory(name="mega2"), "mega2", ("mega2",))
        self.assertEqual(caught_managed.exception.code, "EXTERNAL_PG_UNRELATED_DB_MISSING")

        sentinel = UnrelatedPg(create_fails=True)
        sentinel.permanent["mega2_freeze_live"] = ["keep-me"]
        with self.assertRaises(mg.MigrateError) as caught_create:
            mg.probe_unrelated_database_rw(lambda: sentinel, "unrelated", ("mega2",))
        self.assertEqual(caught_create.exception.code, "EXTERNAL_PG_UNRELATED_DB_WRITE_FAILED")
        self.assertEqual(sentinel.permanent.get("mega2_freeze_live"), ["keep-me"])
        self.assertFalse(any(sql.startswith("DROP TABLE") for sql, _params in sentinel.executed))
        self.assertTrue(sentinel.closed)

    def test_dl66_unrelated_database_instance_reuse_and_second_connection(self):
        foreign = FreshUnrelatedFactory(identity={
            "server_addr": "other",
            "server_port": 5432,
            "started_at": "2026-12-01 00:00:00",
        })
        pg = D66FakeStatsPg(("mega2", "views"))
        with self.assertRaises(mg.MigrateError) as caught_foreign:
            mg.external_pg_freeze_probes(**probe_kwargs(pg, foreign))
        self.assertEqual(caught_foreign.exception.code, "EXTERNAL_PG_UNRELATED_DB_INSTANCE_MISMATCH")

        reused = UnrelatedPg()
        pg_reuse = D66FakeStatsPg(("mega2", "views"))
        with self.assertRaises(mg.MigrateError) as caught_reuse:
            mg.external_pg_freeze_probes(**probe_kwargs(pg_reuse, lambda: reused))
        self.assertEqual(caught_reuse.exception.code, "EXTERNAL_PG_UNRELATED_DB_REUSED_SESSION")

        calls = {"n": 0}

        def fail_second():
            calls["n"] += 1
            if calls["n"] > 1:
                raise RuntimeError("managed instance refused a new B connection")
            return UnrelatedPg()

        pg_second = D66FakeStatsPg(("mega2", "views"))
        with self.assertRaises(mg.MigrateError) as caught_second:
            mg.external_pg_freeze_probes(**probe_kwargs(pg_second, fail_second))
        self.assertEqual(caught_second.exception.code, "EXTERNAL_PG_UNRELATED_DB_READ_FAILED")

    def test_dl66_readonly_begin_failure_is_unproven(self):
        pg = D66FakeStatsPg(("mega2",))

        def connect(database):
            class Session:
                def query(self, sql, params=()):
                    return [{"db": database}]

                def execute(self, sql, params=()):
                    if sql.startswith("BEGIN"):
                        raise RuntimeError("connection lost")
                    return 1

                def close(self):
                    return None

            return Session()

        with self.assertRaises(mg.MigrateError) as caught:
            mg.probe_readonly_transaction_channel(pg, ("mega2",), connect=connect)
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_READONLY_CHANNEL_UNPROVEN")

    def test_dl66_readonly_unrelated_write_error_is_unproven(self):
        pg = D66FakeStatsPg(("mega2",))

        def connect(database):
            class Session:
                def query(self, sql, params=()):
                    return [{"db": database}]

                def execute(self, sql, params=()):
                    if sql.startswith("BEGIN") or sql.startswith("ROLLBACK"):
                        return 1
                    raise RuntimeError("relation mega2_export_probe does not exist")

                def close(self):
                    return None

            return Session()

        with self.assertRaises(mg.MigrateError) as caught:
            mg.probe_readonly_transaction_channel(pg, ("mega2",), connect=connect)
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_READONLY_CHANNEL_UNPROVEN")

    def test_dl66_export_cli_stays_closed(self):
        out = io.StringIO()
        err = io.StringIO()
        code = mg.migrate_cli(["export", "--intent=drill"], out=out, err=err)
        self.assertEqual(code, 2)
        self.assertIn("MIGRATE_EXPORT_NOT_YET_ENABLED", err.getvalue())
        err_cutover = io.StringIO()
        code_cutover = mg.migrate_cli(["export", "--intent=cutover"], out=out, err=err_cutover)
        self.assertEqual(code_cutover, 2)
        self.assertIn("MIGRATE_EXPORT_NOT_YET_ENABLED", err_cutover.getvalue())

    def test_dl66_public_export_cli_distinguishes_drill_and_cutover(self):
        script = _ROOT / "deploy-local.sh"
        self.assertTrue(script.is_file())
        cases = (
            (["--non-interactive", "migrate", "export", "--intent=drill"], "MIGRATE_EXPORT_NOT_YET_ENABLED"),
            (["--non-interactive", "migrate", "export", "--intent=cutover"], "MIGRATE_CUTOVER_NOT_YET_ENABLED"),
        )
        for argv, code in cases:
            holder = tempfile.TemporaryDirectory()
            self.addCleanup(holder.cleanup)
            env = {
                "PATH": os.environ.get("PATH", ""),
                "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
                "HOME": holder.name,
                "MEGA2_DEPLOY_DIR": holder.name,
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            completed = subprocess.run(
                [str(script), *argv],
                env=env,
                capture_output=True,
                text=True,
                cwd=str(_ROOT),
            )
            blob = completed.stdout + completed.stderr
            self.assertEqual(completed.returncode, 78)
            self.assertIn(code, blob)


if __name__ == "__main__":
    unittest.main()
