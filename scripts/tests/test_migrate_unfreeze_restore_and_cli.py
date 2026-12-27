"""DL-78: reverse apply_order PG restore and rollback-compose .Image rebuild without :latest."""
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import migrator as mg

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


RENDERED_COMPOSE = (
    "services:\n"
    "  mega2:\n    image: mega2:app\n    ports: [\"9000:9000\"]\n    volumes: [\"/srv/mp/data:/var/lib/mega2\"]\n"
    "  redis:\n    image: redis:app\n    volumes: [\"/srv/mp/redis:/data\"]\n"
)
RENDERED_COMPOSE_SHA256 = hashlib.sha256(RENDERED_COMPOSE.encode("utf-8")).hexdigest()


def write_rendered_compose(root):
    path = Path(root) / "deploy-local.compose.yml"
    path.write_text(RENDERED_COMPOSE, encoding="utf-8")
    return path


def freeze_services():
    return {
        "mega2": {
            "service": "mega2", "existed": True, "cid": "cid-mega2", "image_ref": "mega2:latest",
            "image_id": "sha256:mega2", "repo_digests": ["mega2@sha256:mega2"],
            "rollback_tag": mg.freeze_rollback_tag("tx-1", "mega2"), "rendered_compose_sha256": RENDERED_COMPOSE_SHA256,
            "was_running": True, "restart_policy": "unless-stopped", "max_retry_count": 0,
        },
        "redis": {
            "service": "redis", "existed": True, "cid": "cid-redis", "image_ref": "redis:latest",
            "image_id": "sha256:redis", "repo_digests": ["redis@sha256:redis"],
            "rollback_tag": mg.freeze_rollback_tag("tx-1", "redis"), "rendered_compose_sha256": RENDERED_COMPOSE_SHA256,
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
            "mega2": {"orig_managed_db_acl": ["mega2_app=c/postgres"], "orig_managed_db_settings": [],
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
        self.compose_image = None
        self.volumes = {}
        self.run_stdout = ""

    def run(self, argv):
        argv = [str(part) for part in argv]
        self.calls.append(argv)
        command = argv[0]
        if command == "inspect" and len(argv) == 2:
            target = argv[1]
            if target in self.containers:
                return 0, json.dumps([self.containers[target]]), ""
            for doc in self.containers.values():
                if str(doc.get("Id") or "") == target:
                    return 0, json.dumps([doc]), ""
            return 1, "", "no such container: %s" % target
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
            if "-f" not in argv:
                return 1, "", "compose requires -f"
            compose_file = argv[argv.index("-f") + 1]
            if not Path(compose_file).is_file():
                return 1, "", "compose file missing: %s" % compose_file
            if "up" in argv:
                if not self.compose_up_ok:
                    return 1, "", "compose up failed"
                names = []
                tokens = argv[argv.index("up") + 1:]
                index = 0
                while index < len(tokens):
                    token = tokens[index]
                    if token in ("-p", "--project-name", "-f", "--file"):
                        index += 2
                        continue
                    if token.startswith("-") or token == "never":
                        index += 1
                        continue
                    names.append(token)
                    index += 1
                project = "mega2"
                if "-p" in argv:
                    project = argv[argv.index("-p") + 1]
                for name in names:
                    source = self.containers.get(name)
                    if source is None:
                        return 1, "", "unknown compose service: %s" % name
                    image_id = self.compose_image or source.get("Image")
                    tag = None
                    created = json.loads(json.dumps(source))
                    created["Id"] = "cid-rebuilt-" + name
                    created["Name"] = "/%s-%s-1" % (project, name)
                    created["Image"] = image_id
                    self.containers["%s-%s-1" % (project, name)] = created
                    self.containers[created["Id"]] = created
                self.running_services.update(names)
            if "ps" in argv:
                return 0, "\n".join(sorted(self.running_services)), ""
            return 0, "", ""
        if command == "run":
            return 0, self.run_stdout, ""
        if command in ("rm", "exec", "volume", "ps"):
            return 0, "", ""
        return 1, "", "unsupported command: %s" % command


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
        return (1, "", "unsupported host command: %s" % " ".join(argv))

    def argvs(self):
        return [" ".join(argv) for argv in self.calls]


class UnfreezeRestoreAndCliTests(TempRootMixin, unittest.TestCase):
    """DL-78: reverse `apply_order` PG restore and the `.Image` rebuild."""

    def make_authority(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        authority = Path(holder.name)
        os.chmod(authority, 0o700)
        document = freeze_document()
        mg.write_freeze_rollback_compose(authority, document["services"], "tx-1")
        return authority, document

    def test_dl78_unfreeze_prepare_locks_and_requires_zero_prepared_xacts(self):
        def connected(sql, params):
            return [{"role": role, "ok": False} for role in params[1]]

        def pending(count):
            return lambda sql, params: [{"pending": count}]

        pg = FakePg([
            ("has_database_privilege(r.rolname, %s, 'CONNECT') AS ok", connected),
            ("pg_terminate_backend", [{"pg_terminate_backend": True}]),
            ("FROM pg_prepared_xacts", pending(0)),
        ])
        result = mg.prepare_external_pg_restore(pg, pg_lock_state(), list(MANAGED_ROLES), maintenance_db="postgres")
        self.assertEqual(pg.executed, [
            'REVOKE CONNECT ON DATABASE "mega2" FROM PUBLIC, "mega2_app", "views_app"',
            'REVOKE CONNECT ON DATABASE "views" FROM PUBLIC, "mega2_app", "views_app"',
        ])
        self.assertEqual(result["prepared_xacts"]["pending"], 0)
        drain_sql = [sql for sql, _params in pg.queries if "pg_terminate_backend" in sql]
        self.assertEqual(len(drain_sql), 1)
        self.assertIn("datname = ANY(%s)", drain_sql[0])
        self.assertIn("pid <> pg_backend_pid()", drain_sql[0])
        self.assertIn("usename = ANY(%s)", drain_sql[0])
        self.assertNotIn(" IN (", drain_sql[0])
        blocked = FakePg([
            ("has_database_privilege(r.rolname, %s, 'CONNECT') AS ok", connected),
            ("pg_terminate_backend", [{"pg_terminate_backend": True}]),
            ("FROM pg_prepared_xacts", pending(1)),
        ])
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.prepare_external_pg_restore(blocked, pg_lock_state(), list(MANAGED_ROLES))
        self.assertEqual(ctx.exception.code, "EXTERNAL_PG_PREPARED_XACTS_PRESENT")

    def test_dl78_pg_restore_is_reverse_apply_order_and_spares_maintenance(self):
        def datacl(sql, params):
            name = params[0]
            if name == "mega2":
                return [{"datname": "mega2", "datacl": ["mega2_app=c/postgres"]}]
            return [{"datname": name, "datacl": ["=Tc/owner", "owner=CTc/owner"]}]

        pg = FakePg([
            ("SELECT datname, datacl FROM pg_database WHERE datname = %s", datacl),
            ("SELECT datname FROM pg_database WHERE datname = %s", [{"datname": UNRELATED_DB}]),
        ])
        result = mg.restore_external_pg_state(pg, pg_lock_state(), maintenance_db="postgres",
                                              unrelated_db=UNRELATED_DB)
        self.assertEqual(pg.executed, [
            'GRANT CONNECT ON DATABASE "views" TO PUBLIC',
            'REVOKE CONNECT ON DATABASE "mega2" FROM PUBLIC',
            'GRANT CONNECT ON DATABASE "mega2" TO "mega2_app"',
            'REVOKE CONNECT ON DATABASE "mega2" FROM "views_app"',
        ])
        self.assertEqual(result["restored"], ["views", "mega2"])
        self.assertEqual(result["maintenance_untouched"], "postgres")
        self.assertFalse([statement for statement in pg.executed if "postgres" in statement])
        self.assertFalse([statement for statement in pg.executed if UNRELATED_DB in statement])
        # The owner is a managed role and lost CONNECT; NULL means it had it.
        owned = pg_lock_state()
        owned["apply_order"] = ["mega2"]
        owned["databases"] = {"mega2": {"orig_managed_db_acl": None, "orig_managed_db_settings": [],
                                        "role_connect": {"own": True}}}
        answers = [["=T/own", "own=CT/own"], ["=Tc/own", "own=CTc/own"]]
        owner = FakePg([("SELECT datname, datacl FROM pg_database WHERE datname = %s",
                         lambda sql, params: [{"datname": "mega2", "datacl": answers.pop(0)}])])
        mg.restore_external_pg_state(owner, owned, maintenance_db="postgres")
        self.assertEqual(owner.executed, ['GRANT CONNECT ON DATABASE "mega2" TO PUBLIC',
                                          'GRANT CONNECT ON DATABASE "mega2" TO "own"'])
        untouched = FakePg([("SELECT datname, datacl FROM pg_database WHERE datname = %s",
                             [{"datname": "mega2", "datacl": None}])])
        self.assertEqual(mg.restore_external_pg_state(untouched, owned, maintenance_db="postgres")["restored"], ["mega2"])
        self.assertEqual(untouched.executed, [])
        state = pg_lock_state()
        state["apply_order"] = ["mega2", "postgres", "views"]
        state["databases"]["postgres"] = {"orig_managed_db_acl": None, "orig_managed_db_settings": [],
                                          "public_connect": True, "role_connect": {}}
        second = FakePg()
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.restore_external_pg_state(second, state, maintenance_db="postgres")
        self.assertEqual(ctx.exception.code, "EXTERNAL_PG_MAINTENANCE_SCOPE")
        self.assertEqual(second.executed, [])

    def test_dl78_rebuild_verifies_image_ids_and_never_touches_latest(self):
        authority, document = self.make_authority()
        docker = FakeDocker(
            containers={
                "mega2": container_doc("mega2", image_id="sha256:mega2"),
                "redis": container_doc("redis", image_id="sha256:redis", policy="no"),
            },
            images={"sha256:mega2", "sha256:redis"},
        )
        result = mg.restore_frozen_services(
                docker, authority, document, "tx-1", rendered_compose=write_rendered_compose(authority),
            )
        self.assertEqual(result["rebuilt"], ["mega2", "redis"])
        self.assertEqual(result["started"], ["mega2"])
        self.assertEqual(result["left_stopped"], ["redis"])
        self.assertFalse(result["shared_latest_touched"])
        compose_calls = [argv for argv in docker.calls if argv and argv[0] == "compose"]
        self.assertEqual(len(compose_calls), 2)
        for argv in compose_calls:
            self.assertIn("--no-start", argv)
            self.assertIn("--no-deps", argv)
            # The rollback pins are layered over the deployment's own compose.
            files = [argv[index + 1] for index, part in enumerate(argv) if part == "-f"]
            self.assertEqual(files, [
                str(authority / "deploy-local.compose.yml"), str(authority / "rollback-compose-tx-1.yml"),
            ])
            self.assertTrue(argv[-1] in ("mega2", "redis"))
            self.assertNotIn("cid-", " ".join(argv))
        self.assertFalse([argv for argv in docker.calls if ":latest" in " ".join(argv)])
        inspects = [argv[1] for argv in docker.calls if argv and argv[0] == "inspect"]
        self.assertIn("mega2-mega2-1", inspects)
        self.assertIn("mega2-redis-1", inspects)
        self.assertNotIn("mega2", inspects)

    def test_dl78_missing_local_image_refuses_with_rollback_image_missing(self):
        authority, document = self.make_authority()
        docker = FakeDocker(
            containers={"mega2": container_doc("mega2", image_id="sha256:mega2"),
                        "redis": container_doc("redis", image_id="sha256:redis")},
            images={"sha256:mega2"},
            missing_images={"sha256:redis"},
        )
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.restore_frozen_services(
                docker, authority, document, "tx-1", rendered_compose=write_rendered_compose(authority),
            )
        self.assertEqual(ctx.exception.code, "ROLLBACK_IMAGE_MISSING")
        self.assertIn("redis@sha256:redis", ctx.exception.message)
        self.assertFalse([argv for argv in docker.calls if argv and argv[0] == "pull"])
        self.assertFalse([argv for argv in docker.calls if argv and argv[0] == "compose"])
        self.assertFalse([argv for argv in docker.calls if argv and argv[0] == "tag"])
        self.assertFalse([argv for argv in docker.calls if "pull" in argv])

    def test_dl78_rollback_compose_with_latest_refuses(self):
        authority, document = self.make_authority()
        path = authority / "rollback-compose-tx-1.yml"
        path.write_text("services:\n  mega2:\n    image: mega2:latest\n    pull_policy: never\n  redis:\n    image: %s\n    pull_policy: never\n" % mg.freeze_rollback_tag("tx-1", "redis"), encoding="utf-8")
        docker = FakeDocker(containers={"mega2": container_doc("mega2", image_id="sha256:mega2")},
                            images={"sha256:mega2"})
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.restore_frozen_services(
                docker, authority, document, "tx-1", rendered_compose=write_rendered_compose(authority),
            )
        self.assertEqual(ctx.exception.code, "SHARED_LATEST_MUTATION")
        self.assertEqual(docker.calls, [])

    def test_dl78_failed_drain_and_maintenance_scope_refuse_before_success(self):
        def connected(sql, params):
            return [{"role": role, "ok": False} for role in params[1]]

        pg = FakePg([
            ("has_database_privilege(r.rolname, %s, 'CONNECT') AS ok", connected),
            ("pg_terminate_backend", [{"pg_terminate_backend": False}]),
            ("FROM pg_prepared_xacts", [{"pending": 0}]),
        ])
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.prepare_external_pg_restore(pg, pg_lock_state(), list(MANAGED_ROLES), maintenance_db="postgres")
        self.assertEqual(ctx.exception.code, "EXTERNAL_PG_DRAIN_FAILED")
        state = pg_lock_state()
        state["apply_order"] = ["postgres", "mega2"]
        state["databases"]["postgres"] = {
            "orig_managed_db_acl": None, "orig_managed_db_settings": [],
            "public_connect": True, "role_connect": {},
        }
        blocked = FakePg()
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.prepare_external_pg_restore(blocked, state, list(MANAGED_ROLES), maintenance_db="postgres")
        self.assertEqual(ctx.exception.code, "EXTERNAL_PG_MAINTENANCE_SCOPE")
        self.assertEqual(blocked.executed, [])

    def test_dl78_public_inheritance_does_not_become_a_direct_role_grant(self):
        state = pg_lock_state()
        state["databases"]["mega2"] = {
            "orig_managed_db_acl": ["=c/postgres"],
            "orig_managed_db_settings": [],
            "public_connect": True,
            "role_connect": {"mega2_app": True},
        }
        state["apply_order"] = ["mega2"]

        def datacl(sql, params):
            return [{"datname": params[0], "datacl": ["=c/postgres"]}]

        pg = FakePg([("SELECT datname, datacl FROM pg_database WHERE datname = %s", datacl)])
        mg.restore_external_pg_state(pg, state, maintenance_db="postgres")
        self.assertEqual(pg.executed, [
            'GRANT CONNECT ON DATABASE "mega2" TO PUBLIC',
            'REVOKE CONNECT ON DATABASE "mega2" FROM "mega2_app"',
        ])
        self.assertFalse([sql for sql in pg.executed if 'TO "mega2_app"' in sql])

    def test_dl78_rebuild_refuses_omitted_implicit_and_drifted_images(self):
        authority, document = self.make_authority()
        path = authority / "rollback-compose-tx-1.yml"
        path.write_text("services:\n", encoding="utf-8")
        docker = FakeDocker(
            containers={"mega2": container_doc("mega2", image_id="sha256:mega2"),
                        "redis": container_doc("redis", image_id="sha256:redis")},
            images={"sha256:mega2", "sha256:redis"},
        )
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.restore_frozen_services(
                docker, authority, document, "tx-1", rendered_compose=write_rendered_compose(authority),
            )
        self.assertEqual(ctx.exception.code, "ROLLBACK_COMPOSE_DRIFT")
        self.assertEqual(docker.calls, [])
        authority, document = self.make_authority()
        path = authority / "rollback-compose-tx-1.yml"
        path.write_text(
            "services:\n  mega2:\n    image: mega2\n    pull_policy: never\n  redis:\n    image: %s\n    pull_policy: never\n"
            % mg.freeze_rollback_tag("tx-1", "redis"),
            encoding="utf-8",
        )
        docker = FakeDocker(
            containers={"mega2": container_doc("mega2", image_id="sha256:mega2"),
                        "redis": container_doc("redis", image_id="sha256:redis")},
            images={"sha256:mega2", "sha256:redis"},
        )
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.restore_frozen_services(
                docker, authority, document, "tx-1", rendered_compose=write_rendered_compose(authority),
            )
        self.assertEqual(ctx.exception.code, "SHARED_LATEST_MUTATION")
        self.assertFalse([argv for argv in docker.calls if argv and argv[0] == "tag"])
        authority, document = self.make_authority()
        docker = FakeDocker(
            containers={"mega2": container_doc("mega2", image_id="sha256:mega2"),
                        "redis": container_doc("redis", image_id="sha256:redis", policy="no")},
            images={"sha256:mega2", "sha256:redis"},
        )
        docker.compose_image = "sha256:drift"
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.restore_frozen_services(
                docker, authority, document, "tx-1", rendered_compose=write_rendered_compose(authority),
            )
        self.assertEqual(ctx.exception.code, "ROLLBACK_IMAGE_DRIFT")

    def test_dl78_rebuild_requires_the_recorded_deployment_compose(self):
        for mutate, code in (
            (lambda path: None, "ROLLBACK_RENDERED_COMPOSE_MISSING"),
            (lambda path: write_rendered_compose(path.parent).write_text("services: {}\n", encoding="utf-8"),
             "ROLLBACK_RENDERED_COMPOSE_DRIFT"),
        ):
            authority, document = self.make_authority()
            path = authority / "deploy-local.compose.yml"
            mutate(path)
            docker = FakeDocker(images={"sha256:mega2", "sha256:redis"})
            for supplied in (path, None) if not path.exists() else (path,):
                with self.assertRaises(mg.MigrateError) as ctx:
                    mg.restore_frozen_services(docker, authority, document, "tx-1", rendered_compose=supplied)
                self.assertEqual(ctx.exception.code, code)
            self.assertEqual(docker.calls, [])

    def test_dl78_rollback_tags_carry_the_frozen_project(self):
        authority, document = self.make_authority()
        document["project"] = "acme"
        docker = FakeDocker(images={"sha256:mega2", "sha256:redis"})
        rendered = write_rendered_compose(authority)
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.restore_frozen_services(docker, authority, document, "tx-1", project="acme", rendered_compose=rendered)
        self.assertEqual(ctx.exception.code, "ROLLBACK_COMPOSE_DRIFT")
        for name in ("mega2", "redis"):
            tag = mg.freeze_rollback_tag("tx-1", name, "acme")
            document["services"][name]["rollback_tag"] = document["rollback_tags"][name] = tag
        mg.write_freeze_rollback_compose(authority, document["services"], "tx-1")
        docker = FakeDocker(
            containers={"mega2": container_doc("mega2", image_id="sha256:mega2"),
                        "redis": container_doc("redis", image_id="sha256:redis", policy="no")},
            images={"sha256:mega2", "sha256:redis"},
        )
        result = mg.restore_frozen_services(
            docker, authority, document, "tx-1", project="acme", rendered_compose=rendered,
        )
        self.assertEqual(result["rebuilt"], ["mega2", "redis"])
        self.assertEqual(mg.owned_rollback_tags(document, "tx-1"), {
            "mega2": "mega2-rollback/acme/tx-1:mega2", "redis": "mega2-rollback/acme/tx-1:redis"})

    def test_dl78_unrelated_probe_requires_database_b_identity(self):
        pg = FakePg([(mg.UNRELATED_INSTANCE_SQL, [{"system_identifier": "7300000000000000001"}])])
        document = {"external_pg_lock_state": pg_lock_state()}
        for unrelated in (UnrelatedPg("postgres"), UnrelatedPg(instance="other"), UnrelatedPg(fail_after=0), None):
            with self.assertRaises(mg.MigrateError):
                mg.plan_external_pg_recovery(
                    pg, document, list(MANAGED_ROLES), maintenance_db="postgres",
                    unrelated_db=UNRELATED_DB, unrelated_pg=unrelated,
                )
        live = UnrelatedPg()
        probe = mg.plan_external_pg_recovery(
            pg, document, list(MANAGED_ROLES), maintenance_db="postgres",
            unrelated_db=UNRELATED_DB, unrelated_pg=live,
        )
        self.assertEqual(probe()["token"], live.tokens[-1])
        self.assertEqual(len(set(live.tokens)), 2)
        self.assertEqual(pg.executed, [])

    def test_dl78_grant_options_return_and_a_downgrade_is_refused(self):
        state = pg_lock_state()
        state["apply_order"] = ["mega2"]
        state["databases"] = {"mega2": {
            "orig_managed_db_acl": ["mega2_app=c*/postgres", "views_app=c/postgres"],
            "orig_managed_db_settings": [], "role_connect": {"mega2_app": True, "views_app": True},
        }}

        def pg(readback):
            return FakePg([("SELECT datname, datacl FROM pg_database WHERE datname = %s",
                            [{"datname": "mega2", "datacl": readback}])])

        kept = pg(["mega2_app=c*/postgres", "views_app=c/postgres"])
        mg.restore_external_pg_state(kept, state, maintenance_db="postgres")
        self.assertEqual(kept.executed, [
            'REVOKE CONNECT ON DATABASE "mega2" FROM PUBLIC',
            'GRANT CONNECT ON DATABASE "mega2" TO "mega2_app" WITH GRANT OPTION',
            'GRANT CONNECT ON DATABASE "mega2" TO "views_app"',
        ])
        for readback in (["mega2_app=c/postgres", "views_app=c/postgres"],
                         ["mega2_app=c*/postgres", "views_app=c*/postgres"],
                         ["=c/postgres", "mega2_app=c*/postgres", "views_app=c/postgres"]):
            with self.assertRaises(mg.MigrateError) as ctx:
                mg.restore_external_pg_state(pg(readback), state, maintenance_db="postgres")
            self.assertEqual(ctx.exception.code, "EXTERNAL_PG_PREIMAGE_MISMATCH")

    def test_dl78_unfreeze_cli_stays_closed(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(mg, "MIGRATE_UNFREEZE_CLI_OPEN", False):
            self.assertEqual(mg.migrate_cli(["unfreeze"], out=out, err=err), 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_UNFREEZE_NOT_YET_ENABLED")


class MigrateCliEntryTests(unittest.TestCase):
    """GC-06: migrate helpers are reached from the real installer CLI."""

    def test_dl78_deploy_local_migrate_export_is_wired(self):
        script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        env = os.environ.copy()
        env["HOME"] = holder.name
        env["MEGA2_DEPLOY_DIR"] = holder.name
        proc = subprocess.run(
            [str(script), *["migrate", "export", "--intent=cutover"]],
            capture_output=True, text=True, check=False, env=env,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("CUTOVER_BUNDLE_REQUIRED", proc.stderr)
        self.assertNotIn("MIGRATE_CUTOVER_NOT_YET_ENABLED", proc.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)
        drill = subprocess.run(
            [str(script), *["migrate", "export", "--intent=drill"]],
            capture_output=True, text=True, check=False, env=env,
        )
        self.assertEqual(drill.returncode, 2)
        self.assertIn("DRILL_CONSISTENT_SOURCE_REQUIRED", drill.stderr)
        self.assertNotIn("MIGRATE_EXPORT_NOT_YET_ENABLED", drill.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", drill.stderr)
        self.assertEqual(os.listdir(holder.name), [])

    def test_dl78_deploy_local_migrate_unfreeze_is_wired(self):
        script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        env = os.environ.copy()
        env["HOME"] = holder.name
        env["MEGA2_DEPLOY_DIR"] = holder.name
        proc = subprocess.run(
            [str(script), *["migrate", "unfreeze"]],
            capture_output=True, text=True, check=False, env=env,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("MIGRATE_DRIVERS_REQUIRED", proc.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)
