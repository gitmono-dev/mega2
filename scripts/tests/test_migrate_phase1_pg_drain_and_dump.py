"""DL-74: Phase 1 external PG drain, isolated pg_dump, embedded frozen PGDATA export."""
import fcntl
import hashlib
import io
import json
import os
import shutil
import stat
import sys
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import backup_restore as br
from deploy_local.py import manifest as mf
from deploy_local.py import migrator as mg
from deploy_local.py import platform_probe as pp

CONTROL_ROLES = ("mega2_admin", "mega2_export")
MANAGED_ROLES = ("mega2_app", "views_app")
MANAGED_DBS = ("mega2", "views")
UNRELATED_DB = "unrelated"


def setUpModule():
    """No test may resolve, let alone unfreeze, a real deployment of this machine."""
    deploy = tempfile.mkdtemp()
    unittest.addModuleCleanup(shutil.rmtree, deploy, True)
    patcher = mock.patch.dict(os.environ, {"MEGA2_DEPLOY_DIR": deploy})
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


def manifest_doc(root=None, **overrides):
    document = {
        "schema_version": 1,
        "manifest_version": 1,
        "project": "mega2",
        "deployment_id": "dep-0001",
        "authority_root": str(root) if root is not None else "",
        "generation": 3,
        "authority_tx_id": 0,
        "challenge_state": "clean",
        "active_grant": None,
        "pinned_images": {},
    }
    document.update(overrides)
    return document


def write_manifest(root, **overrides):
    path = Path(root) / "deployment-manifest.json"
    path.write_text(json.dumps(manifest_doc(root, **overrides)), encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def container_doc(name, image_id="sha256:aaa", running=True, policy="unless-stopped"):
    return {
        "Name": "/" + name,
        "Id": "cid-" + name,
        "Image": image_id,
        "Config": {"Image": "mega2:" + name},
        "State": {
            "Status": "running" if running else "exited",
            "Running": running,
            "ExitCode": 0,
            "StartedAt": "2026-12-17T00:00:00Z",
        },
        "HostConfig": {"RestartPolicy": {"Name": policy}},
        "RestartCount": 0,
    }


def mst2_identity_answer(sql, params, database, *, oid=16391, system_id="7300000000000000001", triggers=1):
    """Catalog answers of one database that carries the real mst2 metadata family."""
    if sql == br.PG_CONTROL_SQL:
        return [{"system_identifier": system_id}]
    if sql == br.PG_CURRENT_DATABASE_SQL:
        return [{"datname": database}]
    if sql == br.PG_DATABASE_OID_SQL:
        return [{"oid": oid}] if params == (database,) else []
    if sql == br.PG_RELATION_SCHEMA_SQL:
        return [{"schema_name": {"mst2_metadata_namespace": "public",
                                 "mst2_metadata_family_identity": "mst2_meta"}[params[0]]}]
    if sql == br.PG_NAMESPACE_SQL % '"public"':
        return [{"database_name": database, "database_oid": oid, "core_schema_oid": 2200, "storage_uuid": "s-1",
                 "metadata_schema": "mst2_meta", "graph_domain": "qualified-v1", "namespace_uuid": "n-1"}]
    if sql == br.PG_FAMILY_SQL % '"mst2_meta"':
        return [{"namespace_uuid": "n-1", "storage_uuid": "s-1", "core_schema_oid": 2200, "metadata_schema_oid": 9}]
    if sql == mg.QUALIFIED_FAMILY_TRIGGER_SQL:
        return [{"triggers": triggers}] if params == (
            "mst2_metadata_family_identity", "mst2_metadata_identity_immutable") else [{"triggers": 0}]
    return None


class Mst2IdentityPg:
    """An instance whose managed databases carry the mst2 metadata family."""

    def __init__(self, database="postgres", *, system_identifier="7300000000000000001", triggers=1, queries=None):
        self.database = database
        self.system_identifier = system_identifier
        self.triggers = triggers
        self.queries = [] if queries is None else queries

    def for_database(self, database):
        return Mst2IdentityPg(database, system_identifier=self.system_identifier,
                              triggers=self.triggers, queries=self.queries)

    def query(self, sql, params=()):
        self.queries.append((self.database, sql, tuple(params)))
        answer = mst2_identity_answer(sql, tuple(params), self.database,
                                      system_id=self.system_identifier, triggers=self.triggers)
        if answer is None:
            raise AssertionError("unexpected identity SQL: %s" % sql)
        return answer


class FakePg:
    """Answers by SQL substring, passing the bound parameters to callables."""

    def __init__(self, answers=None, default=()):
        self.answers = list(answers or [])
        self.default = list(default)
        self.queries = []
        self.executed = []

    def _guard(self, sql, params):
        text = " ".join(str(sql).split())
        if " IN (" in text and " IN (SELECT " not in text:
            raise AssertionError("SQL must bind lists with ANY(%s), not IN (...): " + str(sql))
        if any(isinstance(item, (list, tuple)) for item in params) and "ANY(%s)" not in text:
            raise AssertionError("list parameters require ANY(%s): " + str(sql))
        if "ANY(%s)" in text and not any(isinstance(item, (list, tuple)) for item in params):
            raise AssertionError("ANY(%s) requires a bound list parameter: " + str(sql))
        if "pg_terminate_backend" in text and "pid <> pg_backend_pid()" not in text:
            raise AssertionError("drain must exclude pg_backend_pid(): " + str(sql))

    def _rows(self, sql, params):
        self._guard(sql, params)
        for needle, rows in self.answers:
            if needle in sql:
                return list(rows(sql, params) if callable(rows) else rows)
        return list(self.default)

    def query(self, sql, params=()):
        bound = tuple(params)
        self.queries.append((sql, bound))
        return self._rows(sql, bound)

    def execute(self, sql, params=()):
        bound = tuple(params)
        self._guard(sql, bound)
        self.executed.append(sql)
        return 1

    def statements(self):
        return [sql for sql, _params in self.queries]


def standard_answers(
    *,
    rolsuper=False,
    rolcreaterole=True,
    signal_backend=True,
    control_direct=True,
    schema_create=True,
    unrelated_shared=False,
    unrelated_readable=True,
    role_connect=True,
    managed_datacl=None,
    settings_rows=None,
    gucs_rows=None,
    prepared_xacts=0,
    failed_sql=None,
):
    """The standard migration preflight catalog answers, tunable per test."""
    control_datacl = (
        ["%s=c/postgres" % role for role in CONTROL_ROLES]
        if control_direct
        else ["=Tc/postgres"]
    )

    def database_row(sql, params):
        name = params[0]
        return [{"datname": name, "datacl": managed_datacl, "datconnlimit": -1}]

    def control_row(sql, params):
        roles, databases = params[0], params[1]
        rows = []
        for role in roles:
            for db in databases:
                rows.append({
                    "role": role,
                    "db": db,
                    "ok": role_connect and control_direct,
                    "datacl": control_datacl,
                })
        return rows

    def role_connect_row(sql, params):
        db, roles = params[0], params[1]
        return [{"role": role, "ok": role_connect} for role in roles]

    def unrelated_row(sql, params):
        if not unrelated_readable:
            raise RuntimeError("catalog read-back failed")
        datacl = ["%s=c/postgres" % MANAGED_ROLES[0]] if unrelated_shared else None
        return [{"datname": params[0], "datacl": datacl}]

    answers = [
        ("FROM pg_roles WHERE rolname = %s", [{
            "rolname": "mega2_export",
            "rolsuper": rolsuper,
            "rolcreaterole": rolcreaterole,
            "rolbypassrls": False,
        }]),
        ("pg_signal_backend", [{"ok": signal_backend}]),
        ("has_database_privilege(r.rolname, d.datname, 'CONNECT')", control_row),
        ("has_database_privilege(r.rolname, %s, 'CONNECT') AS ok ", role_connect_row),
        ("has_schema_privilege", [{"ok": schema_create, "db": "mega2"}]),
        ("datconnlimit", database_row),
        ("FROM pg_db_role_setting", settings_rows if settings_rows is not None else []),
        ("FROM pg_settings", gucs_rows if gucs_rows is not None else []),
        ("FROM pg_stat_activity", []),
        ("pg_auth_members", []),
        ("FROM pg_shdepend", [{"shared": 0}]),
        ("SELECT datname, datacl FROM pg_database WHERE datname = %s", unrelated_row),
        ("FROM pg_prepared_xacts", [{"pending": prepared_xacts}]),
    ]
    if failed_sql:
        answers.insert(0, (failed_sql, None))
    return answers


def freeze_inputs(**overrides):
    inputs = {
        "project": "mega2",
        "deployment_id": "dep-0001",
        "generation": 3,
        "freeze_seq": 7,
        "services": [{
            "service": "mega2",
            "existed": True,
            "cid": "cid-mega2",
            "image_ref": "mega2:latest",
            "image_id": "sha256:aaa",
            "repo_digests": ["mega2@sha256:aaa"],
            "rollback_tag": "mega2-rollback-migrate/tx-1/mega2",
            "rendered_compose_sha256": "0" * 64,
            "was_running": True,
            "restart_policy": "unless-stopped",
            "max_retry_count": 0,
        }],
        "mount_groups": {"mp": ["data"]},
        "binds": [{"mount": "mp", "src_path": "mp/data"}],
        "ports": {"mega2": 9000},
        "redis": {"appendonly": "yes"},
        "rustfs": {"volumes": ["rustfs-data"]},
        "storage_paths": ["mp/data"],
    }
    inputs.update(overrides)
    return inputs


def preflight_kwargs(root, **overrides):
    kwargs = {
        "manifest_path": Path(root) / "deployment-manifest.json",
        "authority_root": str(root),
        "pg": None,
        "managed_dbs": list(MANAGED_DBS),
        "managed_roles": list(MANAGED_ROLES),
        "control_roles": list(CONTROL_ROLES),
        "apply_order": ["mega2", "views"],
        "maintenance_db": "postgres",
        "export_role": "mega2_export",
        "unrelated_db": UNRELATED_DB,
        "schema": "mega2",
        "business_dsn_role": "mega2_app",
        "freeze_inputs": freeze_inputs(),
    }
    kwargs.update(overrides)
    return kwargs


def freeze_services():
    return {
        "mega2": {
            "service": "mega2", "existed": True, "cid": "cid-mega2", "image_ref": "mega2:latest",
            "image_id": "sha256:mega2", "repo_digests": ["mega2@sha256:mega2"],
            "rollback_tag": mg.freeze_rollback_tag("tx-1", "mega2"), "rendered_compose_sha256": "0" * 64,
            "was_running": True, "restart_policy": "unless-stopped", "max_retry_count": 0,
        },
        "redis": {
            "service": "redis", "existed": True, "cid": "cid-redis", "image_ref": "redis:latest",
            "image_id": "sha256:redis", "repo_digests": ["redis@sha256:redis"],
            "rollback_tag": mg.freeze_rollback_tag("tx-1", "redis"), "rendered_compose_sha256": "1" * 64,
            "was_running": False, "restart_policy": "no", "max_retry_count": 0,
        },
        "website": mg.absent_service_tuple("website"),
    }


def pg_lock_state():
    return {
        "apply_order": ["mega2", "views"],
        "lock_phase": "unmodified",
        "maintenance_db": "postgres",
        "databases": {
            "mega2": {"orig_managed_db_acl": None, "orig_managed_db_settings": [],
                      "public_connect": False, "role_connect": {"mega2_app": True, "views_app": False}},
            "views": {"orig_managed_db_acl": None, "orig_managed_db_settings": [],
                      "public_connect": True, "role_connect": {}},
        },
    }


def freeze_document():
    manifest = {
        "external_pg": {"lock_state": pg_lock_state()},
        "mount_groups": {},
        "binds": [],
        "ports": {},
    }
    document = mg.build_pre_freeze_state(
        tx_id="tx-1", project="mega2", freeze_seq=7, services=freeze_services(), freeze_manifest=manifest,
    )
    document["rollback_tags"] = {
        "mega2": mg.freeze_rollback_tag("tx-1", "mega2"),
        "redis": mg.freeze_rollback_tag("tx-1", "redis"),
    }
    return document


class TempRootMixin:
    """A temporary authority root with a manifest on disk."""

    def make_root(self, **manifest_overrides):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        root = Path(holder.name)
        os.chmod(root, 0o700)
        write_manifest(root, **manifest_overrides)
        return root


class VfsFlag:
    """A statvfs-like answer with one `f_flag` value."""

    def __init__(self, flag):
        self.f_flag = flag


class FakeDocker:
    """Records every argv; container state follows update/stop/start/tag."""

    def __init__(self, containers=None, images=None, missing_images=(), compose_up_ok=True):
        self.containers = {name: json.loads(json.dumps(doc)) for name, doc in (containers or {}).items()}
        self.images = set(images or ())
        self.missing_images = set(missing_images)
        self.tags = {}
        self.calls = []
        self.started = []
        self.running_services = set()
        self.compose_up_ok = compose_up_ok
        self.volumes = {}
        self.run_stdout = ""
        self.ps_result = None
        self.dump_bytes = b"PGDMP-custom-format"
        self.binds = {}

    def run(self, *argv):
        if len(argv) == 1 and isinstance(argv[0], (list, tuple)):
            argv = argv[0]
        argv = [str(part) for part in argv]
        self.calls.append(argv)
        command = argv[0]
        if command == "ps":
            return self.ps_result or (0, "".join(name + "\n" for name in sorted(self.containers)), "")
        if command == "inspect" and len(argv) == 2:
            for name, doc in self.containers.items():
                if argv[1] in (name, doc.get("Id")):
                    return 0, json.dumps([doc]), ""
            return 1, "", "no such container: %s" % argv[1]
        if command == "tag":
            self.tags[argv[2]] = argv[1]
            return 0, "", ""
        if command == "update":
            name = argv[-1]
            policy = argv[1].split("=", 1)[1]
            self.containers[name]["HostConfig"]["RestartPolicy"]["Name"] = policy
            return 0, "", ""
        if command == "stop":
            name = argv[-1]
            state = self.containers[name]["State"]
            state["Running"] = False
            state["Status"] = "exited"
            return 0, "", ""
        if command == "start":
            name = argv[-1]
            state = self.containers[name]["State"]
            state["Running"] = True
            state["Status"] = "running"
            self.started.append(name)
            return 0, "", ""
        if command == "image" and argv[1] == "inspect":
            ref = argv[2]
            if ref in self.missing_images:
                return 1, "", "no such image"
            if ref in self.images or ref in self.tags:
                return 0, "[]", ""
            return 1, "", "no such image"
        if command == "image" and argv[1] == "rm":
            self.tags.pop(argv[2], None)
            return 0, "", ""
        if command == "compose":
            if "up" in argv:
                if not self.compose_up_ok:
                    return 1, "", "compose up failed"
                names = [token for token in argv[argv.index("up") + 1:] if not token.startswith("-")]
                index = 0
                while index < len(names):
                    if names[index] == "never":
                        del names[index]
                        continue
                    index += 1
                self.running_services.update(names)
            if "ps" in argv:
                return 0, "\n".join(sorted(self.running_services)), ""
            return 0, "", ""
        if command == "run":
            if "--network" not in argv or argv[argv.index("--network") + 1] != "none":
                return 1, "", "export run must use --network none"
            binds = dict(
                reversed(argv[index + 1].rsplit(":", 1)[0].split(":", 1))
                for index, part in enumerate(argv) if part == "-v"
            )
            if "-d" in argv and "--name" in argv:
                # The isolated server: its socket appears once it is up.
                self.binds[argv[argv.index("--name") + 1]] = binds
                (Path(binds[br.PG_SOCKET_MOUNT]) / ".s.PGSQL.5432").write_text("", encoding="utf-8")
                return 0, argv[argv.index("--name") + 1] + "\n", ""
            if "--entrypoint" in argv and argv[argv.index("--entrypoint") + 1] == "pg_dump":
                if "-U" not in argv or "-Fc" not in argv:
                    return 1, "", "pg_dump requires -Fc, -d and -U"
                self._write_dump(argv, binds)
            return 0, self.run_stdout, ""
        if command == "exec" and "pg_dump" in argv:
            if argv[1] not in self.binds:
                return 1, "", "no running server %s" % argv[1]
            self._write_dump(argv, self.binds[argv[1]])
            return 0, "", ""
        if command in ("rm", "exec", "volume"):
            return 0, "", ""
        return 1, "", "unsupported command: %s" % command

    def _write_dump(self, argv, binds):
        if self.dump_bytes is not None:
            target = argv[argv.index("-f") + 1]
            mount = str(Path(target).parent)
            (Path(binds[mount]) / Path(target).name).write_bytes(self.dump_bytes)


class UnrelatedPg:
    """An independent session on database B of the same instance."""

    def __init__(self, database=UNRELATED_DB, instance="7300000000000000001", fail_after=None):
        self.database = database
        self.instance = instance
        self.tokens = []
        self.fail_after = fail_after

    def query(self, sql, params=()):
        if sql == mg.UNRELATED_CURRENT_DB_SQL:
            return [{"db": self.database}]
        if sql == mg.UNRELATED_INSTANCE_SQL:
            return [{"system_identifier": self.instance}]
        if sql == mg.UNRELATED_DB_EXISTS_SQL:
            return [{"datname": params[0]}] if params == (self.database,) else []
        if sql == mg.UNRELATED_LIVE_READ_SQL:
            return [{"live": 1}]
        if sql == mg.UNRELATED_LIVE_SELECT_SQL:
            return [{"token": token} for token in self.tokens]
        raise AssertionError("unexpected SQL on B: %s" % sql)

    def execute(self, sql, params=()):
        if sql == mg.UNRELATED_LIVE_WRITE_SQL:
            if self.fail_after is None or len(self.tokens) < self.fail_after:
                self.tokens.append(params[0])
        return 1


class FakeHost:
    """Records every host argv and answers `lvs` / `systemctl` style probes."""

    def __init__(self, answers=None):
        self.answers = list(answers or [])
        self.calls = []

    def run(self, argv):
        argv = [str(part) for part in argv]
        self.calls.append(argv)
        for needle, result in self.answers:
            if needle in " ".join(argv):
                return result(argv) if callable(result) else result
        return (0, "", "")

    def argvs(self):
        return [" ".join(argv) for argv in self.calls]


class Phase1PgDrainAndDumpTests(TempRootMixin, unittest.TestCase):
    """DL-74: Phase 1 external PG drain, isolated dump and embedded PGDATA."""

    def lock_state(self):
        return {
            "apply_order": ["mega2", "views"],
            "lock_phase": "unmodified",
            "maintenance_db": "postgres",
            "databases": {
                "mega2": {"orig_managed_db_acl": None, "orig_managed_db_settings": []},
                "views": {"orig_managed_db_acl": None, "orig_managed_db_settings": []},
            },
        }

    def pg(self, prepared=0):
        def still_connected(sql, params):
            return [{"role": role, "ok": False} for role in params[1]]

        return FakePg([
            ("has_database_privilege(r.rolname, %s, 'CONNECT') AS ok", still_connected),
            ("pg_terminate_backend", [{"pg_terminate_backend": True}]),
            ("FROM pg_prepared_xacts", [{"pending": prepared}]),
            ("SELECT 1 AS live", [{"live": 1}]),
            (mg.UNRELATED_INSTANCE_SQL, [{"system_identifier": "7300000000000000001"}]),
        ])

    def dump_kwargs(self, pg, **overrides):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        root = Path(holder.name)
        kwargs = {
            "pg": pg,
            "lock_state": self.lock_state(),
            "managed_dbs": list(MANAGED_DBS),
            "managed_roles": list(MANAGED_ROLES),
            "docker": FakeDocker(),
            "image": "postgres:18.7-alpine3.24",
            "out_dir": str(root / "export"),
            "databases": list(MANAGED_DBS),
            "export_role": "mega2_export",
            "unrelated_db": UNRELATED_DB,
            "unrelated_pg": UnrelatedPg(),
            "pg_socket_dir": "/run/postgresql",
            "maintenance_db": "postgres",
        }
        kwargs["services"] = {
            "mega2": {"existed": True, "cid": "cid-mega2"}, "website": mg.absent_service_tuple("website"),
        }
        kwargs.update(overrides)
        if isinstance(kwargs["docker"], FakeDocker):
            # Phase 1 stopped the container it captured, unless a test put its own there.
            kwargs["docker"].containers.setdefault("mega2", container_doc("mega2", running=False, policy="no"))
        return kwargs

    def test_dl74_external_pg_is_locked_by_one_revoke_connect_per_database(self):
        pg = self.pg()
        result = mg.phase1_disable_and_dump(**self.dump_kwargs(pg))
        self.assertEqual(pg.executed, [
            "REVOKE CONNECT ON DATABASE mega2 FROM PUBLIC, mega2_app, views_app",
            "REVOKE CONNECT ON DATABASE views FROM PUBLIC, mega2_app, views_app",
        ])
        self.assertEqual(result["lock_state"]["lock_phase"], "revoked")
        self.assertEqual(result["lock_state"]["apply_order"], ["mega2", "views"])

    def test_dl74_drain_uses_the_scoped_managed_roles_statement(self):
        pg = self.pg()
        result = mg.phase1_disable_and_dump(**self.dump_kwargs(pg))
        drain_calls = [(sql, params) for sql, params in pg.queries if "pg_terminate_backend" in sql]
        self.assertEqual(len(drain_calls), 1)
        sql, params = drain_calls[0]
        self.assertIn("datname = ANY(%s)", sql)
        self.assertIn("usename = ANY(%s)", sql)
        self.assertIn("pid <> pg_backend_pid()", sql)
        self.assertNotIn(" IN (", sql)
        self.assertEqual(params, (list(MANAGED_DBS), list(MANAGED_ROLES)))
        self.assertEqual(result["drain"]["count"], 1)

    def test_dl74_prepared_xacts_after_the_drain_terminate_the_freeze(self):
        pg = self.pg(prepared=2)
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.phase1_disable_and_dump(**self.dump_kwargs(pg))
        self.assertEqual(ctx.exception.code, "EXTERNAL_PG_PREPARED_XACTS_PRESENT")

    def test_dl74_unrelated_database_stays_reachable_and_untouched(self):
        pg = self.pg()
        result = mg.phase1_disable_and_dump(**self.dump_kwargs(pg))
        self.assertTrue(result["unrelated"]["live"])
        self.assertEqual(result["unrelated"]["unrelated_db"], UNRELATED_DB)
        issued = pg.statements() + pg.executed
        self.assertFalse([sql for sql in issued if UNRELATED_DB in sql])
        bound = [params for _sql, params in pg.queries]
        self.assertFalse([params for params in bound if UNRELATED_DB in params or UNRELATED_DB in str(params)])
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.assert_unrelated_database_untouched(
                pg, UNRELATED_DB, ["REVOKE CONNECT ON DATABASE unrelated FROM PUBLIC"],
            )
        self.assertEqual(ctx.exception.code, "EXTERNAL_PG_UNRELATED_TOUCHED")

    def test_dl74_external_dump_is_isolated_and_uses_the_export_role(self):
        docker = FakeDocker()
        pg = self.pg()
        result = mg.phase1_disable_and_dump(**self.dump_kwargs(pg, docker=docker))
        dump_calls = [argv for argv in docker.calls if "pg_dump" in argv]
        self.assertEqual(len(dump_calls), 2)
        for argv in dump_calls:
            self.assertIn("--network", argv)
            self.assertEqual(argv[argv.index("--network") + 1], "none")
            self.assertIn("-Fc", argv)
            self.assertEqual(argv[argv.index("-U") + 1], "mega2_export")
        databases = sorted(argv[argv.index("-d") + 1] for argv in dump_calls)
        self.assertEqual(databases, ["mega2", "views"])
        self.assertEqual(sorted(item["database"] for item in result["external"]["dumps"]), ["mega2", "views"])

    def test_dl74_embedded_pgdata_dumps_from_a_0700_copy(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        root = Path(holder.name)
        pgdata = root / "pgdata"
        (pgdata / "global").mkdir(parents=True)
        source_mode = stat.S_IMODE(os.stat(pgdata).st_mode)
        (pgdata / "global" / "pg_control").write_bytes(b"control-bytes")
        (pgdata / "PG_VERSION").write_text("18\n", encoding="utf-8")
        docker = FakeDocker()
        docker.run_stdout = "Database cluster state:               shut down\n"
        work_root = root / "work"
        result = mg.frozen_pgdata_dump(docker, "postgres:18.7-alpine3.24", pgdata, work_root, ["mega2"])
        self.assertEqual(result["copy"]["root_mode"], 0o700)
        self.assertEqual(result["network"], "none")
        server = [item for item in docker.calls if item[:2] == ["run", "-d"]][0]
        self.assertEqual(server[server.index("--network") + 1], "none")
        name = server[server.index("--name") + 1]
        argv = [item for item in docker.calls if "pg_dump" in item][0]
        # The dump talks to that running server, and the server is removed again.
        self.assertEqual(argv[:2], ["exec", name])
        self.assertIn("-Fc", argv)
        self.assertEqual(docker.calls[-1], ["rm", "-f", name])
        self.assertEqual(Path(result["dumps"][0]["dump"]).read_bytes(), b"PGDMP-custom-format")
        self.assertFalse((work_root / "pgdata-copy").exists())
        self.assertEqual(result["control"]["state"], "shut down")
        self.assertTrue(result["source_unchanged"])
        self.assertEqual(stat.S_IMODE(os.stat(pgdata).st_mode), source_mode)

    def test_dl74_embedded_pgdata_requires_a_clean_pg_controldata_shutdown(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        root = Path(holder.name)
        pgdata = root / "pgdata"
        pgdata.mkdir()
        (pgdata / "PG_VERSION").write_text("18\n", encoding="utf-8")
        docker = FakeDocker()
        docker.run_stdout = "Database cluster state:               in production\n"
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.frozen_pgdata_dump(docker, "postgres:18.7-alpine3.24", pgdata, root / "work", ["mega2"])
        self.assertEqual(ctx.exception.code, "PGDATA_NOT_CLEAN")

    def test_dl74_embedded_pgdata_source_disk_stays_untouched(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        root = Path(holder.name)
        pgdata = root / "pgdata"
        pgdata.mkdir()
        (pgdata / "PG_VERSION").write_text("18\n", encoding="utf-8")
        before = mg.tree_digest(pgdata)
        docker = FakeDocker()
        docker.run_stdout = "Database cluster state:               shut down\n"
        mg.frozen_pgdata_dump(docker, "postgres:18.7-alpine3.24", pgdata, root / "work", ["mega2"])
        self.assertEqual(mg.tree_digest(pgdata), before)
        with mock.patch.object(mg, "tree_digest", side_effect=["before-digest", "after-digest"]):
            with self.assertRaises(mg.MigrateError) as ctx:
                mg.frozen_pgdata_dump(docker, "postgres:18.7-alpine3.24", pgdata, root / "work2", ["mega2"])
        self.assertEqual(ctx.exception.code, "PGDATA_MUTATED")


    def test_dl74_running_container_without_a_stop_barrier_refuses_the_drain(self):
        pg = self.pg()
        docker = FakeDocker(containers={"mega2": container_doc("mega2")})
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.phase1_disable_and_dump(**self.dump_kwargs(pg, docker=docker))
        self.assertEqual(ctx.exception.code, "STOP_BARRIER_OPEN")
        self.assertEqual(pg.executed, [])
        self.assertFalse([sql for sql, _params in pg.queries if "pg_terminate_backend" in sql])

    def test_dl74_an_unreadable_stop_barrier_is_not_a_closed_one(self):
        def stopped(**state):
            doc = container_doc("mega2", running=False, policy="no")
            doc["State"].update(state)
            return doc

        replaced = dict(stopped(), Id="cid-other")
        cases = {
            "missing CID": ({"docker": FakeDocker(containers={"mega2": replaced})}, None),
            "no state": ({"docker": FakeDocker(containers={"mega2": {"Id": "cid-mega2"}})}, None),
            "restart policy": ({"docker": FakeDocker(
                containers={"mega2": container_doc("mega2", running=False)})}, None),
            "not exited": ({"docker": FakeDocker(containers={"mega2": stopped(Status="created")})}, None),
            "no captured CID": ({}, {"mega2": {"existed": True, "cid": ""}}),
            "no services": ({}, {}),
        }
        for label, (overrides, services) in cases.items():
            pg = self.pg()
            kwargs = self.dump_kwargs(pg, **overrides)
            if services is not None:
                kwargs["services"] = services
            with self.assertRaises(mg.MigrateError) as ctx:
                mg.phase1_disable_and_dump(**kwargs)
            self.assertEqual(ctx.exception.code, "STOP_BARRIER_OPEN", label)
            self.assertEqual(pg.executed, [], label)

    def test_dl74_the_barrier_ignores_the_anchor_and_other_projects(self):
        docker = FakeDocker(containers={
            "mega2-auth-mega2": container_doc("mega2-auth-mega2", policy="always"),
            "other-project-web-1": container_doc("other-project-web-1"),
        })
        result = mg.phase1_disable_and_dump(**self.dump_kwargs(self.pg(), docker=docker))
        self.assertEqual(len(result["external"]["dumps"]), 2)
        self.assertTrue(docker.containers["other-project-web-1"]["State"]["Running"])

    def test_dl74_an_existing_revocation_is_read_back_and_not_repeated(self):
        state = dict(self.lock_state(), lock_phase="revoked", revoked=True)
        pg = self.pg()
        result = mg.phase1_disable_and_dump(**self.dump_kwargs(pg, lock_state=state))
        self.assertEqual(pg.executed, [])
        self.assertEqual(result["lock_state"]["lock_phase"], "revoked")
        self.assertEqual(result["drain"]["count"], 1)
        reopened = self.pg()
        reopened.answers.insert(0, (
            "has_database_privilege(r.rolname, %s, 'CONNECT') AS ok",
            lambda sql, params: [{"role": role, "ok": True} for role in params[1]],
        ))
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.phase1_disable_and_dump(**self.dump_kwargs(reopened, lock_state=dict(state)))
        self.assertEqual(ctx.exception.code, "EXTERNAL_PG_CONNECT_STILL_OPEN")
        self.assertFalse([sql for sql, _params in reopened.queries if "pg_terminate_backend" in sql])

    def test_dl74_dump_plan_is_refused_before_the_first_revoke(self):
        for overrides, code in (
            ({"databases": ["mega2"]}, "PG_EXPORT_FAILED"),
            ({"databases": []}, "PG_EXPORT_FAILED"),
            ({"databases": ["mega2"], "embedded_databases": ["views"]}, "PG_EXPORT_FAILED"),
            ({"docker": None}, "PG_EXPORT_FAILED"),
            ({"pg_socket_dir": "db.example.internal"}, "PG_EXPORT_ENDPOINT_UNSUPPORTED"),
            ({"pg_socket_dir": None}, "PG_EXPORT_ENDPOINT_UNSUPPORTED"),
            ({"unrelated_pg": None}, "EXTERNAL_PG_UNRELATED_DB_MISSING"),
            ({"unrelated_pg": UnrelatedPg(database="mega2")}, "EXTERNAL_PG_UNRELATED_DB_MISSING"),
            ({"unrelated_pg": UnrelatedPg(instance="1")}, "EXTERNAL_PG_UNRELATED_DB_MISSING"),
            ({"unrelated_pg": UnrelatedPg(fail_after=0)}, "EXTERNAL_PG_UNRELATED_DB_WRITE_FAILED"),
        ):
            pg = self.pg()
            with self.assertRaises(mg.MigrateError) as ctx:
                mg.phase1_disable_and_dump(**self.dump_kwargs(pg, **overrides))
            self.assertEqual(ctx.exception.code, code, overrides)
            self.assertEqual(pg.executed, [], overrides)

    def test_dl74_unrelated_database_is_written_again_after_the_dumps(self):
        unrelated = UnrelatedPg()
        mg.phase1_disable_and_dump(**self.dump_kwargs(self.pg(), unrelated_pg=unrelated))
        self.assertEqual(len(set(unrelated.tokens)), 2)
        pg = self.pg()
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.phase1_disable_and_dump(**self.dump_kwargs(pg, unrelated_pg=UnrelatedPg(fail_after=1)))
        self.assertEqual(ctx.exception.code, "EXTERNAL_PG_UNRELATED_DB_WRITE_FAILED")
        self.assertEqual(len(pg.executed), 2)

    def test_dl74_dsn_socket_host_selects_the_dump_endpoint(self):
        class Dsn:
            def __init__(self, dsn):
                self.dsn = dsn

        for dsn in ("postgresql:///mega2?host=%2Fsrv%2Fpg", "host=/srv/pg dbname=mega2"):
            self.assertEqual(mg.external_pg_socket_dir(Dsn(dsn)), "/srv/pg")
        for dsn in ("postgresql://u@db.internal:5432/mega2", "host=10.0.0.5 dbname=mega2"):
            with self.assertRaises(mg.MigrateError) as ctx:
                mg.external_pg_socket_dir(Dsn(dsn))
            self.assertEqual(ctx.exception.code, "PG_EXPORT_ENDPOINT_UNSUPPORTED")

    def test_dl74_a_zero_exit_without_a_custom_dump_is_a_failure(self):
        for payload in (None, b"", b"-- plain sql"):
            docker = FakeDocker()
            docker.dump_bytes = payload
            with self.assertRaises(mg.MigrateError) as ctx:
                mg.phase1_disable_and_dump(**self.dump_kwargs(self.pg(), docker=docker))
            self.assertEqual(ctx.exception.code, "PG_EXPORT_FAILED")

    def test_dl74_a_session_that_survives_the_drain_stops_the_freeze(self):
        pg = self.pg()
        pg.answers.insert(0, ("SELECT pid FROM pg_stat_activity", [{"pid": 7}]))
        docker = FakeDocker()
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.phase1_disable_and_dump(**self.dump_kwargs(pg, docker=docker))
        self.assertEqual(ctx.exception.code, "EXTERNAL_PG_DRAIN_FAILED")
        self.assertFalse([argv for argv in docker.calls if "pg_dump" in argv])

    def test_dl74_control_roles_must_keep_connect_after_the_revoke(self):
        pg = self.pg()
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.phase1_disable_and_dump(**self.dump_kwargs(pg, control_roles=["mega2_export"]))
        self.assertEqual(ctx.exception.code, "EXTERNAL_PG_CONTROL_CONNECT_MISSING")


class Phase1IdentityAndSealTests(TempRootMixin, unittest.TestCase):
    """DL-144: pg-physical-identity.json binding field and the chmod -R a-w seal."""

    def identity_pg(self, **kwargs):
        return Mst2IdentityPg(**kwargs)

    def dumps(self, root, databases=MANAGED_DBS):
        dumps = []
        for database in databases:
            path = Path(root) / ("%s.dump" % database)
            path.write_bytes(b"PGDMP-custom-format")
            dumps.append({"database": database, "dump": str(path)})
        return {"dumps": dumps}

    def test_dl144_identity_carries_the_qualified_metadata_family_binding(self):
        document = mg.collect_freeze_pg_identity(self.identity_pg(), list(MANAGED_DBS))
        self.assertEqual(document["schema"], br.PG_IDENTITY_SCHEMA)
        self.assertTrue(document["has_mst2_physical_identity_binding"])
        for database in MANAGED_DBS:
            family = document["databases"][database]["qualified_metadata_family"]
            self.assertEqual(family["database"], database)
            self.assertEqual(family["database_oid"], 16391)
            # The table and trigger mega2 creates in qualified_metadata_family.sql.
            self.assertEqual(family["table"], "mst2_metadata_family_identity")
            self.assertEqual(family["trigger"], "mst2_metadata_identity_immutable")
            self.assertTrue(family["bound"])
        broken = json.loads(json.dumps(document))
        del broken["databases"]["views"]["qualified_metadata_family"]
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.validate_freeze_pg_identity(broken)
        self.assertEqual(ctx.exception.code, "PG_IDENTITY_QUALIFIED_FAMILY_MISSING")

    def test_dl144_identity_reads_every_database_through_its_own_session(self):
        pg = self.identity_pg()
        mg.collect_freeze_pg_identity(pg, list(MANAGED_DBS))
        for database in MANAGED_DBS:
            tables = [sql for name, sql, _params in pg.queries if name == database]
            self.assertIn(br.PG_NAMESPACE_SQL % '"public"', tables)
            self.assertIn(br.PG_FAMILY_SQL % '"mst2_meta"', tables)

        class OneConnection(Mst2IdentityPg):
            def for_database(self, database):
                return self

        with self.assertRaises(mg.MigrateError) as ctx:
            mg.collect_freeze_pg_identity(OneConnection("mega2"), list(MANAGED_DBS))
        self.assertEqual(ctx.exception.code, "EXTERNAL_PG_DATABASE_MISMATCH")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.collect_freeze_pg_identity(self.identity_pg(triggers=0), list(MANAGED_DBS))
        self.assertEqual(ctx.exception.code, "PG_IDENTITY_QUALIFIED_FAMILY_MISSING")

    def test_dl144_seal_waits_for_a_dump_of_every_managed_database(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        root = Path(holder.name)
        frozen = root / ".mega2-frozen-tx-1-data"
        frozen.mkdir()
        payload = frozen / "payload.bin"
        payload.write_bytes(b"payload")
        mode = stat.S_IMODE(os.stat(payload).st_mode)
        authority = root / "authority"
        authority.mkdir(mode=0o700)
        plain = self.dumps(root)
        Path(plain["dumps"][0]["dump"]).write_bytes(b"-- plain sql")
        for dump_result in (None, {"dumps": []}, self.dumps(authority, MANAGED_DBS[:1]), plain):
            with self.assertRaises(mg.MigrateError) as ctx:
                mg.export_identity_and_seal(
                    pg=self.identity_pg(), managed_dbs=list(MANAGED_DBS), renamed=[{"frozen": str(frozen)}],
                    identity_path=root / br.PG_IDENTITY_FILE, dump_result=dump_result,
                    freeze_document=freeze_document(), authority_root=str(authority),
                )
            self.assertEqual(ctx.exception.code, "PG_EXPORT_FAILED")
            self.assertEqual(stat.S_IMODE(os.stat(payload).st_mode), mode)
            self.assertFalse((root / br.PG_IDENTITY_FILE).exists())

    def test_dl144_seal_refuses_a_path_that_stays_writable(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        frozen = Path(holder.name) / ".mega2-frozen-tx-1-data"
        frozen.mkdir()
        (frozen / "payload.bin").write_bytes(b"payload")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.seal_frozen_groups([{"frozen": str(frozen)}], chmod=lambda _path, _mode: None)
        self.assertEqual(ctx.exception.code, "FREEZE_SEAL_INCOMPLETE")

    def test_dl144_identity_is_written_0600(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        path = Path(holder.name) / br.PG_IDENTITY_FILE
        written = mg.write_freeze_pg_identity(path, mg.collect_freeze_pg_identity(self.identity_pg(), list(MANAGED_DBS)))
        self.assertTrue(written.is_file())
        self.assertEqual(stat.S_IMODE(os.stat(written).st_mode), 0o600)
        document = br.read_pg_physical_identity(written)
        self.assertIn("qualified_metadata_family", document["databases"]["mega2"])
        self.assertEqual([item.name for item in Path(holder.name).iterdir() if item.name.endswith(".tmp")], [])

    def test_dl144_post_dump_seal_removes_every_write_bit(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        root = Path(holder.name) / "mp"
        frozen = root / ".mega2-frozen-tx-1-data"
        (frozen / "nested").mkdir(parents=True)
        payload = frozen / "nested" / "file.txt"
        payload.write_text("data\n", encoding="utf-8")
        marker = frozen / ".mega2-owner-mega2"
        marker.write_text("owner\n", encoding="utf-8")
        original_dir = stat.S_IMODE(os.stat(frozen).st_mode)
        result = mg.seal_frozen_groups([{"frozen": str(frozen)}])
        self.assertEqual(result["writable"], 0)
        for path in (frozen, frozen / "nested", payload, marker):
            mode = stat.S_IMODE(os.stat(path).st_mode)
            self.assertEqual(mode & 0o222, 0, str(path))
        self.assertEqual(result["modes"][str(frozen)]["."], original_dir)
        self.assertEqual(stat.S_IMODE(os.stat(marker).st_mode) & 0o222, 0)
        with self.assertRaises(PermissionError):
            (frozen / "new-file").write_text("nope\n", encoding="utf-8")

    def test_dl144_seal_never_follows_a_symlink_outside_the_group(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        root = Path(holder.name)
        outside = root / "outside.txt"
        outside.write_text("secret\n", encoding="utf-8")
        os.chmod(outside, 0o600)
        frozen = root / "mp" / ".mega2-frozen-tx-1-data"
        frozen.mkdir(parents=True)
        (frozen / "real.txt").write_text("payload\n", encoding="utf-8")
        os.symlink(str(outside), str(frozen / "link.txt"))
        os.symlink(str(root / "dangling"), str(frozen / "dangling.txt"))
        result = mg.seal_frozen_groups([{"frozen": str(frozen)}])
        self.assertEqual(result["writable"], 0)
        self.assertEqual(stat.S_IMODE(os.stat(outside).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(frozen / "real.txt").st_mode) & 0o222, 0)
        with self.assertRaises(PermissionError):
            (frozen / "new-file").write_text("nope\n", encoding="utf-8")

    def test_dl144_export_identity_then_seals_the_group(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        root = Path(holder.name)
        frozen = root / "mp" / ".mega2-frozen-tx-1-data"
        frozen.mkdir(parents=True)
        payload = frozen / "payload.bin"
        payload.write_bytes(b"payload")
        original_dir = stat.S_IMODE(os.stat(frozen).st_mode)
        original_payload = stat.S_IMODE(os.stat(payload).st_mode)
        self.assertNotEqual(original_payload & 0o222, 0)
        identity_path = root / br.PG_IDENTITY_FILE
        authority = root / "authority"
        authority.mkdir()
        os.chmod(authority, 0o700)

        # DL-111 AC3 (post-127 contract): with no freeze state to persist the
        # sealed_modes into, the call refuses before the identity file or any chmod.
        with self.assertRaises(mg.MigrateError) as bare:
            mg.export_identity_and_seal(
                pg=self.identity_pg(),
                managed_dbs=list(MANAGED_DBS),
                renamed=[{"frozen": str(frozen)}],
                identity_path=identity_path,
            )
        self.assertEqual(bare.exception.code, "FREEZE_STATE_MODES")
        self.assertFalse(identity_path.exists())
        self.assertEqual(stat.S_IMODE(os.stat(payload).st_mode), original_payload)
        self.assertEqual(stat.S_IMODE(os.stat(frozen).st_mode), original_dir)
        self.assertFalse(mg.freeze_state_path(authority).exists())

        result = mg.export_identity_and_seal(
            pg=self.identity_pg(),
            managed_dbs=list(MANAGED_DBS),
            renamed=[{"frozen": str(frozen)}],
            identity_path=identity_path,
            dump_result=self.dumps(root),
            freeze_document=freeze_document(),
            authority_root=str(authority),
        )
        self.assertEqual(result["identity"]["path"], str(identity_path))
        self.assertEqual(result["seal"]["sealed"], [str(frozen)])
        self.assertEqual(stat.S_IMODE(os.stat(payload).st_mode) & 0o222, 0)
        persisted = mg.read_pre_freeze_state(str(authority))
        recorded = persisted["sealed_modes"][str(frozen)]
        self.assertEqual(recorded["."], original_dir)
        self.assertEqual(recorded["payload.bin"], original_payload)
        self.assertEqual(result["seal"]["modes"][str(frozen)], recorded)


class MigrateCliEntryTests(unittest.TestCase):
    """GC-06: migrate helpers are reached from the real installer CLI."""

    def test_dl74_deploy_local_migrate_export_is_wired(self):
        script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        proc = subprocess.run(
            [str(script), *["migrate", "export", "--intent=cutover"]],
            capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL,
        )
        # Post-127 the export gates are open: each intent reaches its handler and
        # refuses for its missing input, never for the closed gate.
        self.assertEqual(proc.returncode, 2)
        self.assertIn("CUTOVER_BUNDLE_REQUIRED", proc.stderr)
        self.assertNotIn("MIGRATE_CUTOVER_NOT_YET_ENABLED", proc.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)
        drill = subprocess.run(
            [str(script), *["--non-interactive", "migrate", "export", "--intent=drill"]],
            capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL,
        )
        self.assertEqual(drill.returncode, 2)
        self.assertIn("DRILL_CONSISTENT_SOURCE_REQUIRED", drill.stderr)
        self.assertNotIn("MIGRATE_EXPORT_NOT_YET_ENABLED", drill.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", drill.stderr)
        for argv, flag, open_code, closed_code in (
            (["export", "--intent=cutover"], "MIGRATE_CUTOVER_EXPORT_CLI_OPEN",
             "CUTOVER_BUNDLE_REQUIRED", "MIGRATE_CUTOVER_NOT_YET_ENABLED"),
            (["export", "--intent=drill"], "MIGRATE_DRILL_EXPORT_CLI_OPEN",
             "DRILL_CONSISTENT_SOURCE_REQUIRED", "MIGRATE_EXPORT_NOT_YET_ENABLED"),
        ):
            err = io.StringIO()
            self.assertEqual(mg.migrate_cli(list(argv), err=err), 2)
            self.assertIn(open_code, err.getvalue())
            self.assertNotIn(closed_code, err.getvalue())
            # The closed-gate mapping still holds when the gate is injected closed.
            closed = io.StringIO()
            with mock.patch.object(mg, flag, False):
                self.assertEqual(mg.migrate_cli(list(argv), err=closed), 2)
            self.assertIn(closed_code, closed.getvalue())
            self.assertNotIn(open_code, closed.getvalue())

    def test_dl74_deploy_local_migrate_unfreeze_is_wired(self):
        script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        proc = subprocess.run(
            [str(script), *["migrate", "unfreeze"]],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("MIGRATE_DRIVERS_REQUIRED", proc.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)

    def test_dl144_deploy_local_migrate_export_is_wired(self):
        script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        proc = subprocess.run(
            [str(script), *["migrate", "export", "--intent=cutover"]],
            capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL,
        )
        # Post-127 the export gates are open: each intent reaches its handler and
        # refuses for its missing input, never for the closed gate.
        self.assertEqual(proc.returncode, 2)
        self.assertIn("CUTOVER_BUNDLE_REQUIRED", proc.stderr)
        self.assertNotIn("MIGRATE_CUTOVER_NOT_YET_ENABLED", proc.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)
        drill = subprocess.run(
            [str(script), *["--non-interactive", "migrate", "export", "--intent=drill"]],
            capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL,
        )
        self.assertEqual(drill.returncode, 2)
        self.assertIn("DRILL_CONSISTENT_SOURCE_REQUIRED", drill.stderr)
        self.assertNotIn("MIGRATE_EXPORT_NOT_YET_ENABLED", drill.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", drill.stderr)
        for argv, flag, open_code, closed_code in (
            (["export", "--intent=cutover"], "MIGRATE_CUTOVER_EXPORT_CLI_OPEN",
             "CUTOVER_BUNDLE_REQUIRED", "MIGRATE_CUTOVER_NOT_YET_ENABLED"),
            (["export", "--intent=drill"], "MIGRATE_DRILL_EXPORT_CLI_OPEN",
             "DRILL_CONSISTENT_SOURCE_REQUIRED", "MIGRATE_EXPORT_NOT_YET_ENABLED"),
        ):
            err = io.StringIO()
            self.assertEqual(mg.migrate_cli(list(argv), err=err), 2)
            self.assertIn(open_code, err.getvalue())
            self.assertNotIn(closed_code, err.getvalue())
            # The closed-gate mapping still holds when the gate is injected closed.
            closed = io.StringIO()
            with mock.patch.object(mg, flag, False):
                self.assertEqual(mg.migrate_cli(list(argv), err=closed), 2)
            self.assertIn(closed_code, closed.getvalue())
            self.assertNotIn(open_code, closed.getvalue())

    def test_dl144_deploy_local_migrate_unfreeze_is_wired(self):
        script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        proc = subprocess.run(
            [str(script), *["migrate", "unfreeze"]],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("MIGRATE_DRIVERS_REQUIRED", proc.stderr)
        self.assertNotIn("MIGRATE_UNFREEZE_NOT_YET_ENABLED", proc.stderr)
