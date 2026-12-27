"""Wave 5D Part 2: DL-66 external PG frozen probes."""
import hashlib
import io
import json
import os
import signal
import stat
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_SCRIPTS))
from deploy_local.py import backup_restore as br
from deploy_local.py import manifest as mf
from deploy_local.py import migrator as mg

ed25519 = None
upd = None
if (_SCRIPTS / "deploy_local" / "py" / "ed25519_stdlib.py").is_file():
    from deploy_local.py import ed25519_stdlib as ed25519
if (_SCRIPTS / "deploy_local" / "py" / "updater.py").is_file():
    from deploy_local.py import updater as upd

SALTED_PROBE = {"has_salted_header": False, "header": "", "salt": "0102030405060708"}

RFC8032_VECTORS = (
    (
        "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60",
        "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a",
        "",
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b",
    ),
    (
        "4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb",
        "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c",
        "72",
        "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00",
    ),
    (
        "c5aa8df43f9f837bedb7442f31dcb7b166d38535076f094b85ce3a2e0b4458f7",
        "fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025",
        "af82",
        "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac18ff9b538d16f290ae67f760984dc6594a7c15e9716ed28dc027beceea1ec40a",
    ),
)


class FakePg:
    """Answers queries by SQL substring and records every statement."""

    def __init__(self, answers=None, default=()):
        self.answers = list(answers or [])
        self.default = list(default)
        self.queries = []
        self.executed = []

    def _rows(self, sql, params):
        for needle, rows in self.answers:
            if needle in sql:
                return list(rows(sql, params) if callable(rows) else rows)
        return list(self.default)

    def query(self, sql, params=()):
        self.queries.append((sql, tuple(params)))
        return self._rows(sql, tuple(params))

    def execute(self, sql, params=()):
        self.executed.append((sql, tuple(params)))
        return 1


def stats_rows(database, inserted=0, updated=0, deleted=0, reset="2026-12-01 00:00:00"):
    return [{
        "datname": database,
        "tup_inserted": inserted,
        "tup_updated": updated,
        "tup_deleted": deleted,
        "stats_reset": reset,
    }]


class FakeSignalModule:
    """Captures the SIGTERM handler registered by `install_sigterm_wipe`."""

    SIGTERM = 15

    def __init__(self):
        self.handlers = {}

    def signal(self, signum, handler):
        self.handlers[signum] = handler
        return None


class MutableSentinel:
    """A cross-storage sentinel whose digest the test can move."""

    def __init__(self, value="W"):
        self.value = value

    def digest(self):
        return hashlib.sha256(self.value.encode("utf-8")).hexdigest()


def export_gate_expectations():
    """DL-66 pins the closed gate until DL-114 opens drill export."""
    return {
        "drill": "DRILL_CONSISTENT_SOURCE_REQUIRED",
        "cutover": "MIGRATE_CUTOVER_NOT_YET_ENABLED",
    }


class SqlStateError(Exception):
    def __init__(self, sqlstate, message):
        super().__init__(message)
        self.sqlstate = sqlstate


class StepClock:
    def __init__(self):
        self.now = 0

    def __call__(self):
        self.now += 1
        return self.now


def revoke_gate_expectation():
    """The current revoke-receipt gate code: closed before DL-94, receipt-required after."""
    if bool(getattr(mg, "MIGRATE_REVOKE_RECEIPT_CLI_OPEN", False)):
        return "REVOKE_RECEIPT_REQUIRED"
    return "MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED"

class D66FakeStatsPg(FakePg):
    """Counters move only when the test advances them between t0 and t1."""

    def __init__(self, managed_dbs, *, delta=(0, 0, 0), reset_change=False,
                 prepared_rows=(), role_super=False, role_connect=False):
        super().__init__()
        self.managed_dbs = list(managed_dbs)
        self.delta = tuple(delta)
        self.reset_change = reset_change
        self.prepared_rows = list(prepared_rows)
        self.role_super = role_super
        self.role_connect = role_connect
        self.sample_calls = 0

    def query(self, sql, params=()):
        self.queries.append((sql, tuple(params)))
        if "FROM pg_prepared_xacts" in sql:
            return list(self.prepared_rows)
        if "FROM pg_stat_database" in sql:
            self.sample_calls += 1
            advanced = self.sample_calls > 1
            rows = []
            for database in self.managed_dbs:
                inserted = self.delta[0] if advanced else 0
                updated = self.delta[1] if advanced else 0
                deleted = self.delta[2] if advanced else 0
                reset = "2026-12-02 00:00:00" if (advanced and self.reset_change) else "2026-12-01 00:00:00"
                rows.append(stats_rows(database, inserted, updated, deleted, reset)[0])
            return rows
        if "has_database_privilege" in sql:
            roles, databases = params[0], params[1]
            rows = []
            for role in roles:
                for database in databases:
                    rows.append({
                        "rolname": role,
                        "datname": database,
                        "rolsuper": self.role_super,
                        "can_connect": self.role_connect,
                    })
            return rows
        return []

    def connect_database(self, name):
        parent = self

        class Session:
            def query(self, sql, params=()):
                if "current_database" in sql:
                    return [{"db": name}]
                return parent.query(sql, params)

            def execute(self, sql, params=()):
                return parent.execute(sql, params)

        return Session()

    def execute(self, sql, params=()):
        self.executed.append((sql, tuple(params)))
        if "INSERT INTO" in sql or "CREATE TEMP TABLE" in sql:
            raise SqlStateError("25006", "cannot execute in a read-only transaction")
        return 1


class UnrelatedPg:
    """A small live database `B` that accepts real SQL reads and writes."""

    def __init__(self, name="unrelated"):
        self.name = name
        self.tables = {}
        self.queries = []
        self.executed = []

    def query(self, sql, params=()):
        self.queries.append((sql, tuple(params)))
        if "current_database" in sql:
            return [{"db": self.name}]
        if "pg_database" in sql:
            return [{"datname": params[0]}] if params[0] == self.name else []
        if sql.startswith("SELECT 1 AS live"):
            return [{"live": 1}]
        if "SELECT token FROM mega2_freeze_live" in sql:
            return [{"token": token} for token in self.tables.get("mega2_freeze_live", [])]
        return []

    def execute(self, sql, params=()):
        self.executed.append((sql, tuple(params)))
        if "DROP TABLE" in sql:
            self.tables.pop("mega2_freeze_live", None)
            return 1
        if "CREATE TEMP TABLE mega2_freeze_live" in sql:
            self.tables["mega2_freeze_live"] = []
            return 1
        if "INSERT INTO mega2_freeze_live" in sql:
            self.tables["mega2_freeze_live"].append(params[0])
            return 1
        raise AssertionError("unexpected SQL on the unrelated database: %s" % sql)


class D66ExternalProbeTests(unittest.TestCase):
    def test_dl66_frozen_probes_quiescent_managed_databases(self):
        pg = D66FakeStatsPg(("mega2", "views"), role_super=False, role_connect=False)
        unrelated = UnrelatedPg()
        refused_calls = []

        def business_connect(role, database):
            refused_calls.append((role, database))
            raise SqlStateError("42501", "permission denied for database")

        report = mg.external_pg_freeze_probes(
            pg=pg,
            managed_dbs=("mega2", "views"),
            managed_roles=("mega2_app", "views_app"),
            unrelated_db="unrelated",
            unrelated_connect=lambda: unrelated,
            business_connect=business_connect,
            business_dsn_role="mega2_app",
            clock=StepClock(),
        )
        self.assertEqual(report["quiescence"]["tup_delta"], 0)
        self.assertEqual(report["quiescence"]["stats_reset_changed"], 0)
        self.assertEqual(report["prepared_xacts"]["prepared_xacts"], 0)
        self.assertEqual(report["prepared_xacts_tail"]["prepared_xacts"], 0)
        self.assertEqual(report["roles"]["superuser_true"], 0)
        self.assertEqual(report["roles"]["connect_true"], 0)
        self.assertEqual(report["unrelated_database"]["read"], True)
        self.assertEqual(report["unrelated_database"]["write"], True)
        self.assertEqual(report["readonly_channel"]["insert_success"], 0)
        self.assertEqual(report["readonly_channel"]["create_temp_success"], 0)
        self.assertEqual(sorted(refused_calls), [("mega2_app", "mega2"), ("mega2_app", "views")])

    def test_dl66_tup_delta_and_stats_reset_are_refused(self):
        pg = D66FakeStatsPg(("mega2",), delta=(3, 0, 0))
        def business_connect(role, database):
            raise SqlStateError("42501", "permission denied for database")

        with self.assertRaises(mg.MigrateError) as caught:
            mg.external_pg_freeze_probes(
                pg=pg, managed_dbs=("mega2",), managed_roles=("mega2_app",), unrelated_db="unrelated",
                unrelated_connect=lambda: UnrelatedPg(), business_connect=business_connect,
                business_dsn_role="mega2_app", clock=StepClock(),
            )
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_FREEZE_ACTIVITY")
        pg_reset = D66FakeStatsPg(("mega2",), reset_change=True)
        with self.assertRaises(mg.MigrateError) as caught_reset:
            mg.external_pg_freeze_probes(
                pg=pg_reset, managed_dbs=("mega2",), managed_roles=("mega2_app",), unrelated_db="unrelated",
                unrelated_connect=lambda: UnrelatedPg(), business_connect=business_connect,
                business_dsn_role="mega2_app", clock=StepClock(),
            )
        self.assertEqual(caught_reset.exception.code, "EXTERNAL_PG_FREEZE_ACTIVITY")

    def test_dl66_prepared_xacts_present_refusal_code(self):
        pg = D66FakeStatsPg(("mega2",), prepared_rows=[{"gid": "gx-1", "database": "mega2"}])
        with self.assertRaises(mg.MigrateError) as caught:
            mg.assert_no_frozen_prepared_xacts(pg, ("mega2", "views"))
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_PREPARED_XACTS_PRESENT")

    def test_dl66_business_dsn_still_connecting_is_refused(self):
        def business_connect(role, database):
            class Handle:
                def close(self):
                    return None

            return Handle()

        with self.assertRaises(mg.MigrateError) as caught:
            mg.probe_business_dsn_revoke_refusal(business_connect, "mega2_app", ("mega2",))
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_REVOKE_CONNECT_NOT_PROVEN")

    def test_dl66_readonly_channel_that_accepts_writes_is_refused(self):
        pg = D66FakeStatsPg(("mega2",))

        def connect(database):
            class Session:
                def query(self, sql, params=()):
                    return [{"db": database}]

                def execute(self, sql, params=()):
                    return 1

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

    def test_dl66_unrelated_database_must_keep_real_reads_and_writes(self):
        unrelated = UnrelatedPg()
        result = mg.probe_unrelated_database_rw(lambda: unrelated, "unrelated", ("mega2",))
        self.assertEqual(result["database"], "unrelated")
        self.assertTrue(result["read"])
        self.assertTrue(result["write"])
        self.assertNotIn("mega2_freeze_live", unrelated.tables)
        other = UnrelatedPg("other")
        with self.assertRaises(mg.MigrateError) as caught:
            mg.probe_unrelated_database_rw(lambda: other, "unrelated", ("mega2",))
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_UNRELATED_DB_READ_FAILED")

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

            return Session()

        with self.assertRaises(mg.MigrateError) as caught:
            mg.probe_readonly_transaction_channel(pg, ("mega2",), connect=connect)
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_READONLY_CHANNEL_UNPROVEN")

    def test_dl66_export_cli_stays_closed(self):
        expectations = export_gate_expectations()
        out = io.StringIO()
        err = io.StringIO()
        code = mg.migrate_cli(["export", "--intent=drill"], out=out, err=err)
        self.assertEqual(code, 2)
        self.assertIn(expectations["drill"], err.getvalue())
        err_cutover = io.StringIO()
        code_cutover = mg.migrate_cli(["export", "--intent=cutover"], out=out, err=err_cutover)
        self.assertEqual(code_cutover, 2)
        self.assertIn(expectations["cutover"], err_cutover.getvalue())


if __name__ == "__main__":
    unittest.main()
