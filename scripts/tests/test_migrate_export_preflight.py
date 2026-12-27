"""DL-22: migrate export write preflight, external PG SQL proofs and the single freeze_manifest."""
import io
import json
import os
import shutil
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




class DatabaseSession:
    """One connection of a fake instance, attached to a single database."""

    def __init__(self, pg, database):
        self.pg = pg
        self.database = database

    def query(self, sql, params=()):
        self.pg.queries.append((sql, tuple(params)))
        if sql == br.PG_CURRENT_DATABASE_SQL:
            return [{"datname": self.database}]
        rows = self.pg._rows(sql, tuple(params))
        # A stock per-database answer reports the session it was asked on.
        return [dict(row, db=self.database) if row.get("db") == row.get("expected_db", "") else row for row in rows]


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

    def for_database(self, database):
        return DatabaseSession(self, database)

    def execute(self, sql, params=()):
        bound = tuple(params)
        self._guard(sql, bound)
        self.executed.append((sql, bound))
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
    if managed_datacl is None:
        managed_datacl = list(control_datacl)

    def database_row(sql, params):
        name = params[0]
        return [{"datname": name, "datacl": managed_datacl, "datconnlimit": -1}]

    def schema_row(sql, params):
        return [{"ok": schema_create, "db": params[2], "expected_db": params[2]}]

    def setting_row(sql, params):
        if "setrole <> 0" in sql:
            return []
        return list(settings_rows or [])

    def owner_row(sql, params):
        return [{"db": name, "owner": "postgres"} for name in params[0]]

    def limit_row(sql, params):
        return [{"rolname": role, "rolconnlimit": -1} for role in params[0]]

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
        ("has_schema_privilege", schema_row),
        ("pg_get_userbyid(d.datdba)", owner_row),
        ("d.datdba IN", []),
        ("rolconnlimit", limit_row),
        ("relacl", []),
        ("pg_default_acl", []),
        ("datconnlimit", database_row),
        ("FROM pg_db_role_setting", setting_row),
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


class AnchoredAuthorityDocker:
    """Label-anchored Docker evidence for the settled R2F write-authority contract.

    Answers the authority container/volume inspects with `mf.expected_labels`,
    reports empty successful image/container/volume listings, records every
    call, and delegates anything else to an optional inner fake.
    """

    def __init__(self, authority_root, deployment_id, project="mega2", inner=None):
        self.authority_root = str(authority_root)
        self.deployment_id = str(deployment_id)
        self.project = str(project)
        self.inner = inner
        self.authority_calls = []

    def _labels(self):
        return mf.expected_labels(self.project, self.deployment_id, self.authority_root)

    def authority_answer(self, args):
        name = mf.AUTH_NAME_PREFIX + self.project
        if args[:1] == ("inspect",) and args and args[-1] == name:
            return 0, json.dumps([{
                "Id": "a" * 64,
                "Config": {"Labels": self._labels()},
                "State": {"Running": True},
                "HostConfig": {"RestartPolicy": {"Name": "always"}},
                "Mounts": [{"Type": "volume", "Name": name, "Destination": mf.PIN_MOUNT_TARGET, "RW": False}],
            }]), ""
        if args[:2] == ("volume", "inspect") and args[-1] == name:
            return 0, json.dumps([{"Name": name, "Labels": self._labels()}]), ""
        if args[:1] in (("images",), ("ps",)) or args[:2] in (("image", "ls"), ("container", "ls"), ("volume", "ls")):
            return 0, "", ""
        return None

    def run(self, *args):
        args = tuple(args[0]) if len(args) == 1 and isinstance(args[0], (list, tuple)) else tuple(args)
        answer = self.authority_answer(args)
        if answer is not None:
            self.authority_calls.append(args)
            return answer
        if self.inner is not None:
            return self.inner.run(*args)
        return 1, "", "Error: No such object: %s" % (args[-1] if args else "")

    def __getattr__(self, name):
        inner = self.__dict__.get("inner")
        if inner is None:
            raise AttributeError(name)
        return getattr(inner, name)


def provision_write_authority(testcase, authority_root, deployment_id, project="mega2", inner=None):
    """Give one test a private local authority record plus anchored Docker evidence."""
    if Path(str(authority_root)).parent.name == "secrets":
        # Production layout `<deploy>/secrets/<project>`: the record lives in
        # `<deploy>/.mega2-local-authority`, so roots never share one record.
        if not getattr(testcase, "_local_authority_env_cleared", False):
            testcase.enterContext(mock.patch.dict(os.environ))
            os.environ.pop("MEGA2_LOCAL_AUTHORITY_DIR", None)
            testcase._local_authority_env_cleared = True
        local = None
    else:
        local = getattr(testcase, "_local_authority_dir", None)
    if local is None and Path(str(authority_root)).parent.name != "secrets":
        local = Path(tempfile.mkdtemp(dir=os.environ.get("TMPDIR")))
        testcase.addCleanup(shutil.rmtree, local, True)
        testcase.enterContext(mock.patch.dict(os.environ, {"MEGA2_LOCAL_AUTHORITY_DIR": str(local)}))
        testcase._local_authority_dir = local
    docker = AnchoredAuthorityDocker(authority_root, deployment_id, project=project, inner=inner)
    mf.establish_local_authority_record(deployment_id, project, str(authority_root), docker)
    return docker


class QuietDocker:
    """Docker reader that reports no orphan freeze tags."""

    def orphan_freeze_tags(self):
        return []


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
        "locks_held": True,
        "docker": AnchoredAuthorityDocker(root, "dep-0001", inner=QuietDocker()),
    }
    kwargs.update(overrides)
    return kwargs


class TempRootMixin:
    """A temporary authority root with a manifest on disk."""

    def make_root(self, **manifest_overrides):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        os.chmod(holder.name, 0o700)
        # Production layout `<deploy>/secrets/<project>` keeps the local
        # authority record outside the root, one record per root.
        root = Path(holder.name) / "secrets" / "mega2"
        root.mkdir(mode=0o700, parents=True)
        write_manifest(root, **manifest_overrides)
        deployment_id = manifest_overrides.get("deployment_id", "dep-0001")
        provision_write_authority(self, root, deployment_id, inner=QuietDocker())
        return root


class MigrateExportPreflightTests(TempRootMixin, unittest.TestCase):
    """DL-22: write authority, external PG SQL proofs and the freeze manifest."""

    def test_dl22_export_preflight_refuses_frozen_reentry_before_any_query(self):
        for state in ("cutover-frozen", "migrated-out", "revoke_unfreezing", "PENDING", "committing", "REVOKED", "freezing_failed"):
            root = self.make_root(challenge_state=state)
            pg = FakePg(standard_answers())
            with self.assertRaises(mg.MigrateError) as ctx:
                mg.migrate_export_preflight(**preflight_kwargs(root, pg=pg))
            self.assertEqual(ctx.exception.code, "AUTHORITY_STATE_BLOCKED", state)
            self.assertEqual(pg.queries, [], state)
            self.assertEqual(pg.executed, [], state)

    def test_dl22_export_preflight_refuses_an_active_grant_on_a_clean_state(self):
        root = self.make_root(active_grant={"grant_tx_id": "g-1"})
        pg = FakePg(standard_answers())
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.migrate_export_preflight(**preflight_kwargs(root, pg=pg))
        self.assertEqual(ctx.exception.code, "AUTHORITY_STATE_BLOCKED")
        self.assertEqual(pg.queries, [])

    def test_dl22_export_preflight_accepts_a_clean_and_a_cutover_committed_state(self):
        for state in ("clean", "cutover_committed"):
            root = self.make_root(challenge_state=state)
            pg = FakePg(standard_answers())
            result = mg.migrate_export_preflight(**preflight_kwargs(root, pg=pg))
            self.assertEqual(result["authority"]["op"], mg.MIGRATE_EXPORT_OP)
            self.assertTrue(result["authority"]["allowed"])

    def test_dl22_preflight_requires_a_non_superuser_createrole_grantor(self):
        root = self.make_root()
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.migrate_export_preflight(**preflight_kwargs(root, pg=FakePg(standard_answers(rolcreaterole=False))))
        self.assertEqual(ctx.exception.code, "EXTERNAL_PG_NO_CREATEROLE")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.migrate_export_preflight(**preflight_kwargs(root, pg=FakePg(standard_answers(rolsuper=True))))
        self.assertEqual(ctx.exception.code, "EXTERNAL_PG_SUPERUSER_FORBIDDEN")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.migrate_export_preflight(**preflight_kwargs(root, pg=FakePg(standard_answers(signal_backend=False))))
        self.assertEqual(ctx.exception.code, "EXTERNAL_PG_NO_SIGNAL_BACKEND")

    def test_dl22_preflight_requires_direct_explicit_control_connect(self):
        root = self.make_root()
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.migrate_export_preflight(**preflight_kwargs(root, pg=FakePg(standard_answers(control_direct=False))))
        self.assertEqual(ctx.exception.code, "EXTERNAL_PG_CONTROL_CONNECT_MISSING")
        result = mg.migrate_export_preflight(**preflight_kwargs(root, pg=FakePg(standard_answers())))
        proof = result["control_connect"]["proof"]
        self.assertTrue(proof)
        self.assertTrue(all(entry["direct"] and entry["connect"] for entry in proof.values()))

    def test_dl22_preflight_refuses_overlapping_managed_and_control_roles(self):
        root = self.make_root()
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.migrate_export_preflight(**preflight_kwargs(
                root, pg=FakePg(standard_answers()), managed_roles=["mega2_app", "mega2_admin"],
            ))
        self.assertEqual(ctx.exception.code, "EXTERNAL_PG_ROLE_OVERLAP")

    def test_dl22_preflight_proves_managed_roles_avoid_the_unrelated_database(self):
        root = self.make_root()
        result = mg.migrate_export_preflight(**preflight_kwargs(root, pg=FakePg(standard_answers())))
        isolation = result["isolation"]
        self.assertTrue(isolation["proved"])
        self.assertEqual(isolation["unrelated_db"], UNRELATED_DB)
        self.assertEqual(
            [check["check"] for check in isolation["checks"]],
            ["inherited", "acl", "sessions", "memberships", "shdepend", "datdba"],
        )
        acl = isolation["checks"][1]
        self.assertIn("public_connect", acl)
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.migrate_export_preflight(**preflight_kwargs(root, pg=FakePg(standard_answers(unrelated_shared=True))))
        self.assertEqual(ctx.exception.code, "BACKUP_CONSISTENCY_UNPROVABLE")

    def test_dl22_preflight_requires_business_schema_create_privilege(self):
        root = self.make_root()
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.migrate_export_preflight(**preflight_kwargs(root, pg=FakePg(standard_answers(schema_create=False))))
        self.assertEqual(ctx.exception.code, "EXTERNAL_PG_SCHEMA_CREATE_MISSING")
        result = mg.migrate_export_preflight(**preflight_kwargs(root, pg=FakePg(standard_answers())))
        self.assertTrue(result["schema_create"]["create"])

    def test_dl22_fake_pg_rejects_in_lists_and_unbound_role_arrays(self):
        pg = FakePg(standard_answers())
        with self.assertRaises(AssertionError):
            pg.query("SELECT rolname FROM pg_roles WHERE rolname IN (%s)", (list(MANAGED_ROLES),))
        with self.assertRaises(AssertionError):
            pg.query("SELECT rolname FROM pg_roles WHERE rolname = ANY(%s)", ())
        rows = pg.query(
            "SELECT rolname FROM pg_roles WHERE rolname = ANY(%s)",
            (list(MANAGED_ROLES),),
        )
        self.assertEqual(rows, [])
        root = self.make_root()
        live = FakePg(standard_answers())
        mg.migrate_export_preflight(**preflight_kwargs(root, pg=live))
        bound = [sql for sql, params in live.queries if any(isinstance(item, (list, tuple)) for item in params)]
        self.assertTrue(bound)
        for sql in bound:
            self.assertIn("ANY(%s)", sql)
            self.assertNotRegex(sql, r"\bIN\s*\((?!SELECT)")

    def test_dl22_preflight_samples_one_freeze_manifest_from_the_preimage(self):
        root = self.make_root()
        result = mg.migrate_export_preflight(**preflight_kwargs(root, pg=FakePg(standard_answers())))
        manifest = result["freeze_manifest"]
        self.assertEqual(manifest["schema"], mg.FREEZE_MANIFEST_SCHEMA)
        external = manifest["external_pg"]
        self.assertEqual(external["managed_dbs"], list(MANAGED_DBS))
        self.assertEqual(external["lock_state"]["apply_order"], ["mega2", "views"])
        self.assertEqual(sorted(external["orig_managed_db_acl"]), sorted(MANAGED_DBS))
        self.assertEqual(sorted(external["orig_managed_db_settings"]), sorted(MANAGED_DBS))
        for db in MANAGED_DBS:
            entry = external["lock_state"]["databases"][db]
            for key in mg.EXTERNAL_PG_LOCK_KEYS:
                if key in ("lock_phase", "apply_order"):
                    continue
                self.assertIn(key, entry)
            for key in ("lock_phase", "apply_order"):
                self.assertIn(key, external["lock_state"])
        self.assertEqual(external["lock_state"]["lock_phase"], "unmodified")
        self.assertEqual([svc["service"] for svc in manifest["services"]], ["mega2"])
        self.assertEqual(sorted(manifest["services"][0]), sorted(mg.FREEZE_SERVICE_FIELDS))

    def test_dl22_freeze_manifest_refuses_a_duplicated_database_entry(self):
        lock_state = {
            "apply_order": ["mega2", "views", "mega2"],
            "databases": {
                "mega2": {"orig_managed_db_acl": None, "orig_managed_db_settings": []},
                "views": {"orig_managed_db_acl": None, "orig_managed_db_settings": []},
            },
        }
        inputs = freeze_inputs(external_pg_lock_state=lock_state)
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.build_freeze_manifest(managed_dbs=list(MANAGED_DBS), managed_roles=list(MANAGED_ROLES),
                                     control_roles=list(CONTROL_ROLES), **inputs)
        self.assertEqual(ctx.exception.code, "FREEZE_MANIFEST_DUPLICATE")

    def test_dl22_preflight_keeps_the_maintenance_database_free_of_acl_writes(self):
        root = self.make_root()
        pg = FakePg(standard_answers())
        result = mg.migrate_export_preflight(**preflight_kwargs(root, pg=pg))
        self.assertEqual(pg.executed, [])
        self.assertEqual(result["writes"], 0)
        self.assertTrue(all(sql.lstrip().upper().startswith("SELECT") for sql in pg.statements()))
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.ReadOnlyPg(pg).execute("REVOKE CONNECT ON DATABASE postgres FROM PUBLIC", ())
        self.assertEqual(ctx.exception.code, "WRITE_BEFORE_FREEZE")
        self.assertEqual(pg.executed, [])

    def test_dl22_failed_preflight_leaves_the_site_untouched(self):
        root = self.make_root()
        before = sorted(path.name for path in root.iterdir())
        manifest_bytes = (root / "deployment-manifest.json").read_bytes()
        pg = FakePg(standard_answers(schema_create=False))
        with self.assertRaises(mg.MigrateError):
            mg.migrate_export_preflight(**preflight_kwargs(root, pg=pg))
        self.assertEqual(sorted(path.name for path in root.iterdir()), before)
        self.assertEqual((root / "deployment-manifest.json").read_bytes(), manifest_bytes)
        self.assertEqual(pg.executed, [])
        self.assertFalse(mg.freeze_state_path(root).exists())

    def test_dl22_cli_gates_are_open_post_127(self):
        out, err = io.StringIO(), io.StringIO()
        code = mg.migrate_cli(["export", "--intent=cutover"], out=out, err=err)
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "CUTOVER_BUNDLE_REQUIRED")
        self.assertNotIn("MIGRATE_CUTOVER_NOT_YET_ENABLED", err.getvalue())
        err = io.StringIO()
        self.assertEqual(mg.migrate_cli(["unfreeze"], out=out, err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_DRIVERS_REQUIRED")
        err = io.StringIO()
        missing_receipt = str(Path(tempfile.gettempdir()) / "dl22-absent-receipt.json")
        self.assertFalse(Path(missing_receipt).exists())
        self.assertEqual(mg.migrate_cli(["unfreeze", "--revoke-receipt", missing_receipt], out=out, err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "REVOKE_RECEIPT_REQUIRED")
        self.assertNotIn("NOT_YET_ENABLED", err.getvalue())
        self.assertEqual(out.getvalue(), "")
        with mock.patch.object(mg, "MIGRATE_CUTOVER_EXPORT_CLI_OPEN", False):
            err = io.StringIO()
            code = mg.migrate_cli(["export", "--intent=cutover"], out=out, err=err)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_CUTOVER_NOT_YET_ENABLED")
        with mock.patch.object(mg, "MIGRATE_UNFREEZE_CLI_OPEN", False):
            err = io.StringIO()
            code = mg.migrate_cli(["unfreeze"], out=out, err=err)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_UNFREEZE_NOT_YET_ENABLED")
        with mock.patch.object(mg, "MIGRATE_REVOKE_RECEIPT_CLI_OPEN", False):
            err = io.StringIO()
            code = mg.migrate_cli(["unfreeze", "--revoke-receipt", "/tmp/receipt.json"], out=out, err=err)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED")
        err = io.StringIO()
        code = mg.migrate_cli(["export"], out=out, err=err)
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_EXPORT_INTENT")


    def test_dl22_residual_freeze_file_refuses_before_any_query(self):
        root = self.make_root()
        (root / "pre_freeze_state.json").write_text("{}", encoding="utf-8")
        pg = FakePg(standard_answers())
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.migrate_export_preflight(**preflight_kwargs(root, pg=pg))
        self.assertEqual(ctx.exception.code, "FREEZE_RESIDUAL_PRESENT")
        self.assertEqual(pg.queries, [])

    def test_dl22_missing_locks_or_docker_reader_refuses_before_sql(self):
        root = self.make_root()
        pg = FakePg(standard_answers())
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.migrate_export_preflight(**preflight_kwargs(root, pg=pg, locks_held=False))
        self.assertEqual(ctx.exception.code, "FREEZE_LOCKS_REQUIRED")
        self.assertEqual(pg.queries, [])
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.migrate_export_preflight(**preflight_kwargs(root, pg=pg, docker=None))
        self.assertEqual(ctx.exception.code, "MIGRATE_RESIDUAL_READER_REQUIRED")
        self.assertEqual(pg.queries, [])

    def test_dl22_database_named_member_and_inherited_group_are_not_exempt(self):
        root = self.make_root()
        member_answers = standard_answers()
        member_answers = [
            ("pg_auth_members", [{"parent": "mega2_app", "member": "mega2"}])
            if needle == "pg_auth_members" else (needle, rows)
            for needle, rows in member_answers
        ]
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.migrate_export_preflight(**preflight_kwargs(root, pg=FakePg(member_answers)))
        self.assertEqual(ctx.exception.code, "BACKUP_CONSISTENCY_UNPROVABLE")
        group_answers = standard_answers(unrelated_shared=False)
        group_answers = [
            ("pg_auth_members", [{"parent": "shared_grp", "member": "mega2_app"}])
            if needle == "pg_auth_members" else (needle, rows)
            for needle, rows in group_answers
        ]
        group_answers = [
            ("SELECT datname, datacl", lambda sql, params: [{"datname": params[0], "datacl": ["shared_grp=c/postgres"]}])
            if needle == "SELECT datname, datacl FROM pg_database WHERE datname = %s" else (needle, rows)
            for needle, rows in group_answers
        ]
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.migrate_export_preflight(**preflight_kwargs(root, pg=FakePg(group_answers)))
        self.assertEqual(ctx.exception.code, "BACKUP_CONSISTENCY_UNPROVABLE")

    def test_dl22_ownership_uses_refobjid_and_datdba(self):
        root = self.make_root()
        owned = standard_answers()
        owned = [
            ("FROM pg_shdepend", [{"shared": 1}]) if needle == "FROM pg_shdepend" else (needle, rows)
            for needle, rows in owned
        ]
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.migrate_export_preflight(**preflight_kwargs(root, pg=FakePg(owned)))
        self.assertEqual(ctx.exception.code, "BACKUP_CONSISTENCY_UNPROVABLE")
        datdba = standard_answers()
        datdba = [
            ("d.datdba IN", [{"datname": "unrelated"}]) if needle == "d.datdba IN" else (needle, rows)
            for needle, rows in datdba
        ]
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.migrate_export_preflight(**preflight_kwargs(root, pg=FakePg(datdba)))
        self.assertEqual(ctx.exception.code, "BACKUP_CONSISTENCY_UNPROVABLE")
        root_ok = self.make_root()
        live = FakePg(standard_answers())
        mg.migrate_export_preflight(**preflight_kwargs(root_ok, pg=live))
        shdepend = [statement for statement, _params in live.queries if "pg_shdepend" in statement][0]
        joined = "\n".join(live.statements())
        self.assertIn("refobjid", shdepend)
        self.assertNotIn("s.objid", shdepend)
        self.assertIn("pg_get_userbyid(m.member)", joined)
        self.assertNotIn("m.rolname", joined)

    def test_dl22_schema_create_is_per_database_and_readonly_proxy_blocks_writes(self):
        root = self.make_root()
        wrong = standard_answers()
        wrong = [
            ("has_schema_privilege", lambda sql, params: [{"ok": True, "db": "postgres", "expected_db": params[2]}])
            if needle == "has_schema_privilege" else (needle, rows)
            for needle, rows in wrong
        ]
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.migrate_export_preflight(**preflight_kwargs(root, pg=FakePg(wrong)))
        self.assertEqual(ctx.exception.code, "EXTERNAL_PG_SCHEMA_CREATE_MISSING")
        pg = FakePg(standard_answers())
        proxy = mg.ReadOnlyPg(pg)
        with self.assertRaises(mg.MigrateError):
            proxy.query("UPDATE dummy SET flag = 1", ())
        self.assertEqual(pg.queries, [])
        with self.assertRaises(mg.MigrateError):
            proxy.query("WITH d AS (DELETE FROM dummy) SELECT 1", ())
        self.assertEqual(pg.queries, [])
        self.assertEqual(mg.acl_role_privileges(["mega2_app=T/a", "mega2_app=c/b"], "mega2_app"), "Tc")
        self.assertIn("c", mg.acl_role_privileges(['"mega2-app"=c/b'], "mega2-app"))

    def test_dl22_one_connection_never_answers_for_every_database(self):
        class OneConnection(FakePg):
            def for_database(self, database):
                return DatabaseSession(self, "mega2")

        pg = OneConnection(standard_answers())
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.sample_managed_db_preimage(pg, list(MANAGED_DBS), ["mega2", "views"], MANAGED_ROLES,
                                          maintenance_db="postgres")
        self.assertEqual(ctx.exception.code, "EXTERNAL_PG_DATABASE_MISMATCH")
        root = self.make_root()
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.migrate_export_preflight(**preflight_kwargs(root, pg=OneConnection(standard_answers())))
        self.assertEqual(ctx.exception.code, "EXTERNAL_PG_DATABASE_MISMATCH")

    def test_dl22_psql_sessions_attach_to_the_named_database(self):
        for dsn, target in (("postgresql://u@h:5432/postgres?sslmode=require", "postgresql://u@h:5432/views?sslmode=require"),
                            ("host=/run/postgresql", "host=/run/postgresql dbname=views")):
            self.assertEqual(mg.PsqlPg(dsn, database="postgres").for_database("views")._target(), target)

    def test_dl22_explicit_business_targets_cover_every_managed_database(self):
        root = self.make_root()
        target = {"role": "mega2_app", "schema": "mega2", "database": "mega2"}
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.migrate_export_preflight(**preflight_kwargs(
                root, pg=FakePg(standard_answers()), business_targets=[target]))
        self.assertEqual(ctx.exception.code, "EXTERNAL_PG_SCHEMA_CREATE_MISSING")
        self.assertIn("views", ctx.exception.message)
        result = mg.migrate_export_preflight(**preflight_kwargs(
            root, pg=FakePg(standard_answers()), business_targets=[target, dict(target, database="views")]))
        self.assertEqual(len(result["schema_create"]["targets"]), 2)

    def test_dl22_connect_inherited_from_public_is_not_a_direct_grant(self):
        pg = FakePg([("has_database_privilege(r.rolname, d.datname, 'CONNECT')", lambda sql, params: [
            {"role": role, "db": db, "ok": True, "datacl": ["=c/postgres"]} for role in params[0] for db in params[1]
        ])])
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.assert_control_roles_direct_connect(pg, list(CONTROL_ROLES), list(MANAGED_DBS), "mega2_export")
        self.assertEqual(ctx.exception.code, "EXTERNAL_PG_CONTROL_CONNECT_MISSING")

    def test_dl22_a_superuser_administrator_is_refused_even_with_a_plain_reader(self):
        def role(sql, params):
            return [{"rolname": params[0], "rolsuper": params[0] == CONTROL_ROLES[0], "rolcreaterole": True}]

        pg = FakePg([("FROM pg_roles WHERE rolname = %s", role)] + standard_answers())
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.assert_grantor_premise(pg, "mega2_export", list(CONTROL_ROLES), list(MANAGED_DBS))
        self.assertEqual(ctx.exception.code, "EXTERNAL_PG_SUPERUSER_FORBIDDEN")
        self.assertIn(CONTROL_ROLES[0], ctx.exception.message)

    def test_dl22_preimage_binds_identity_and_rejects_drift(self):
        root = self.make_root()
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.migrate_export_preflight(**preflight_kwargs(
                root, pg=FakePg(standard_answers()),
                freeze_inputs=freeze_inputs(deployment_id="dep-other", generation=99),
            ))
        self.assertEqual(ctx.exception.code, "FREEZE_MANIFEST_IDENTITY")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.migrate_export_preflight(**preflight_kwargs(
                root, pg=FakePg(standard_answers(managed_datacl=[])),
            ))
        self.assertEqual(ctx.exception.code, "PREIMAGE_DRIFT")
        incomplete = {
            "apply_order": ["mega2", "views"],
            "databases": {"mega2": {field: [] for field in (
                "orig_managed_db_acl", "orig_managed_db_settings", "orig_datacl", "orig_schema_table_acl",
                "orig_role_privs", "orig_db_gucs", "orig_connlimit", "orig_default_acl",
                "orig_role_memberships", "orig_db_settings", "orig_role_connlimits",
            )}},
        }
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.build_freeze_manifest(
                managed_dbs=list(MANAGED_DBS), managed_roles=list(MANAGED_ROLES),
                control_roles=list(CONTROL_ROLES), **freeze_inputs(external_pg_lock_state=incomplete),
            )
        self.assertEqual(ctx.exception.code, "FREEZE_MANIFEST_INCOMPLETE")

    def test_dl22_dedicated_reader_may_omit_createrole_when_admin_has_it(self):
        root = self.make_root()
        answers = standard_answers()

        def role_row(sql, params):
            role = params[0]
            return [{
                "rolname": role,
                "rolsuper": False,
                "rolcreaterole": role == "mega2_admin",
                "rolbypassrls": False,
            }]

        answers = [
            (needle, role_row) if needle == "FROM pg_roles WHERE rolname = %s" else (needle, rows)
            for needle, rows in answers
        ]
        result = mg.migrate_export_preflight(**preflight_kwargs(
            root, pg=FakePg(answers), control_roles=["mega2_admin"],
        ))
        self.assertFalse(result["grantor"]["export_createrole"])
        self.assertIn("mega2_export@views", result["control_connect"]["proof"])
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.migrate_export_preflight(**preflight_kwargs(root, pg=FakePg(standard_answers()), unrelated_db=None))
        self.assertEqual(ctx.exception.code, "BACKUP_CONSISTENCY_UNPROVABLE")


def _replace_answer(answers, needle, rows):
    return [(needle, rows) if item == needle or item[0] == needle else item for item in answers]


class MigrateUnrelatedDatabaseProofTests(TempRootMixin, unittest.TestCase):
    """DL-142: every failed read-back of unrelated database B is unprovable."""

    def _refuse(self, pg):
        root = self.make_root()
        before = sorted(path.name for path in root.iterdir())
        manifest = (root / "deployment-manifest.json").read_bytes()
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.migrate_export_preflight(**preflight_kwargs(root, pg=pg))
        self.assertEqual(ctx.exception.code, "BACKUP_CONSISTENCY_UNPROVABLE")
        self.assertEqual(sorted(path.name for path in root.iterdir()), before)
        self.assertEqual((root / "deployment-manifest.json").read_bytes(), manifest)
        self.assertEqual(pg.executed, [])
        self.assertFalse(mg.freeze_state_path(root).exists())
        for statement in pg.statements():
            self.assertTrue(mg.sql_is_read_only(statement), statement)
        return ctx.exception

    def test_dl142_unreadable_unrelated_database_refuses_as_unprovable(self):
        pg = FakePg(standard_answers(unrelated_readable=False))
        exc = self._refuse(pg)
        self.assertIn(UNRELATED_DB, exc.message)
        self.assertTrue(any(UNRELATED_DB in params for _sql, params in pg.queries))

    def test_dl142_missing_database_row_and_later_catalog_errors_refuse(self):
        missing = _replace_answer(
            standard_answers(), "SELECT datname, datacl FROM pg_database WHERE datname = %s", [],
        )
        codes = [self._refuse(FakePg(missing)).code]

        def boom(sql, params):
            raise RuntimeError("catalog read-back failed")

        for needle in ("FROM pg_stat_activity", "pg_auth_members", "FROM pg_shdepend"):
            answers = _replace_answer(standard_answers(), needle, boom)
            codes.append(self._refuse(FakePg(answers)).code)
        self.assertEqual(codes, ["BACKUP_CONSISTENCY_UNPROVABLE"] * 4)

    def test_dl142_ownership_count_requires_one_integer_and_accepts_genuine_zero(self):
        for rows in ([], [{}], [{"shared": None}], [{"shared": "no"}],
                     [{"shared": 0}, {"shared": 1}], [{"shared": 0}, {"shared": 0}], [{"shared": 0.5}],
                     [{"shared": 0.0}], [{"shared": False}], [{"shared": -1}], [{"shared": "0"}]):
            answers = _replace_answer(standard_answers(), "FROM pg_shdepend", rows)
            self._refuse(FakePg(answers))
        root = self.make_root()
        pg = FakePg(standard_answers())
        result = mg.migrate_export_preflight(**preflight_kwargs(root, pg=pg))
        self.assertTrue(result["isolation"]["proved"])
        shdepend = [statement for statement in pg.statements() if "pg_shdepend" in statement][0]
        joined = "\n".join(pg.statements())
        self.assertIn("refclassid = 'pg_authid'::regclass", shdepend)
        self.assertIn("refobjid", shdepend)
        self.assertNotIn("s.objid", shdepend)
        self.assertIn("pg_get_userbyid(m.member)", joined)
        self.assertNotIn("m.rolname", joined)
        self.assertIn("count(*)", shdepend)

    def test_dl142_unprovable_refusal_writes_nothing(self):
        exc = self._refuse(FakePg(standard_answers(unrelated_readable=False)))
        self.assertEqual(exc.code, "BACKUP_CONSISTENCY_UNPROVABLE")
        self.assertIn(UNRELATED_DB, exc.message)


def isolated_cli_env(testcase):
    """A private HOME/deploy dir so an open migrate entry can never touch the real host state."""
    holder = tempfile.TemporaryDirectory()
    testcase.addCleanup(holder.cleanup)
    os.chmod(holder.name, 0o700)
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": holder.name,
        "TMPDIR": holder.name,
        "MEGA2_DEPLOY_DIR": holder.name,
        "PYTHONDONTWRITEBYTECODE": "1",
    }


class MigrateCliEntryTests(unittest.TestCase):
    """GC-06: migrate helpers are reached from the real installer CLI."""

    def test_dl22_deploy_local_migrate_export_is_wired_and_open_post_127(self):
        script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        proc = subprocess.run(
            [str(script), *["migrate", "export", "--intent=cutover"]],
            capture_output=True, text=True, check=False, env=isolated_cli_env(self),
        )
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("CUTOVER_BUNDLE_REQUIRED", proc.stderr)
        self.assertNotIn("MIGRATE_CUTOVER_NOT_YET_ENABLED", proc.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)

    def test_dl22_deploy_local_migrate_unfreeze_is_wired_and_open_post_127(self):
        script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        proc = subprocess.run(
            [str(script), *["migrate", "unfreeze"]],
            capture_output=True, text=True, check=False, env=isolated_cli_env(self),
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("MIGRATE_DRIVERS_REQUIRED", proc.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)

    def test_dl142_deploy_local_migrate_export_is_open_post_127(self):
        script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        env = isolated_cli_env(self)
        proc = subprocess.run(
            [str(script), "--non-interactive", "migrate", "export", "--intent=cutover"],
            capture_output=True, text=True, check=False, env=env,
        )
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("CUTOVER_BUNDLE_REQUIRED", proc.stderr)
        self.assertNotIn("MIGRATE_CUTOVER_NOT_YET_ENABLED", proc.stderr)
        drill = subprocess.run(
            [str(script), "--non-interactive", "migrate", "export", "--intent=drill"],
            capture_output=True, text=True, check=False, env=env,
        )
        self.assertEqual(drill.returncode, 2)
        self.assertIn("DRILL_CONSISTENT_SOURCE_REQUIRED", drill.stderr)
        self.assertNotIn("MIGRATE_EXPORT_NOT_YET_ENABLED", drill.stderr)
        self.assertEqual(sorted(os.listdir(env["HOME"])), [])

    def test_dl142_deploy_local_migrate_unfreeze_is_open_post_127(self):
        script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        proc = subprocess.run(
            [str(script), "--non-interactive", "migrate", "unfreeze"],
            capture_output=True, text=True, check=False, env=isolated_cli_env(self),
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("MIGRATE_DRIVERS_REQUIRED", proc.stderr)
