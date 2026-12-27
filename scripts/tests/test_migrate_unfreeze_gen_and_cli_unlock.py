"""DL-93: pinned-images refresh, generation +1 / Class B +0, residue cleanup and the opened unfreeze CLI."""
import fcntl
import hashlib
import io
import json
import os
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


class FakePg:
    """Answers by SQL substring, passing the bound parameters to callables."""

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

    def query(self, sql, params=()):
        bound = tuple(params)
        self.queries.append((sql, bound))
        self._guard(sql, bound)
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
                for name in names:
                    if name not in self.containers:
                        return 1, "", "unknown compose service: %s" % name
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


class UnfreezeGenerationAndUnlockTests(TempRootMixin, unittest.TestCase):
    """DL-93: pinned refresh, generation +1 / Class B +0, residue and the unlocked CLI."""

    def fixture(self):
        root = self.make_root(challenge_state="cutover-frozen")
        document = freeze_document()
        mg.write_pre_freeze_state(root, document)
        mg.write_freeze_rollback_compose(root, document["services"], "tx-1")
        br.write_private_file(root / mg.STORAGE_FENCE_VERIFIED_NAME,
                              json.dumps({"schema": mg.STORAGE_FENCE_SCHEMA, "storage_fence_verified": True}))
        docker = FakeDocker(
            containers={"mega2": container_doc("mega2", image_id="sha256:mega2"),
                        "redis": container_doc("redis", image_id="sha256:redis", policy="no")},
            images={"sha256:mega2", "sha256:redis"},
        )
        drivers = {
            "manifest_path": root / "deployment-manifest.json",
            "authority_root": str(root),
            "docker": docker,
            "pg": FakePg([
                ("has_database_privilege(r.rolname, %s, 'CONNECT') AS ok",
                 lambda sql, params: [{"role": role, "ok": False} for role in params[1]]),
                ("pg_terminate_backend", [{"pg_terminate_backend": 11}]),
                ("FROM pg_prepared_xacts", [{"pending": 0}]),
            ]),
            "tx_id": "tx-1",
            "managed_roles": list(MANAGED_ROLES),
            "host": FakeHost(),
            "project": "mega2",
        }
        return {"root": root, "document": document, "docker": docker, "drivers": drivers}

    def test_dl93_run_unfreeze_bumps_the_generation_once_and_clears_the_freeze(self):
        fixture = self.fixture()
        drivers = dict(fixture["drivers"], bump_generation=True)
        result = mg.run_unfreeze(**drivers)
        self.assertTrue(result["ok"])
        self.assertEqual(result["steps"]["pg_barrier"]["prepared_xacts"]["pending"], 0)
        self.assertEqual(result["steps"]["generation"], 4)
        self.assertTrue(result["steps"]["bumped"])
        manifest = json.loads((fixture["root"] / "deployment-manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["generation"], 4)
        self.assertEqual(manifest["challenge_state"], "clean")
        self.assertIsNone(manifest["freeze_intent"])
        residue = mg.count_freeze_residue(
            fixture["docker"], fixture["root"], "tx-1",
            rollback_tags=list(fixture["document"]["rollback_tags"].values()),
        )
        self.assertEqual(mg.freeze_residue_total(residue), 0)
        self.assertFalse(mg.freeze_state_path(fixture["root"]).exists())
        self.assertFalse((fixture["root"] / "rollback-compose-tx-1.yml").exists())
        self.assertFalse((fixture["root"] / mg.STORAGE_FENCE_VERIFIED_NAME).exists())

    def test_dl93_class_b_unfreeze_keeps_the_generation_delta_zero(self):
        fixture = self.fixture()
        result = mg.run_unfreeze(**dict(fixture["drivers"], bump_generation=False))
        self.assertFalse(result["steps"]["bumped"])
        manifest = json.loads((fixture["root"] / "deployment-manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["generation"], 3)
        self.assertEqual(manifest["challenge_state"], "clean")
        residue = mg.count_freeze_residue(
            fixture["docker"], fixture["root"], "tx-1",
            rollback_tags=list(fixture["document"]["rollback_tags"].values()),
        )
        self.assertEqual(mg.freeze_residue_total(residue), 0)

    def test_dl93_pinned_override_and_active_tags_point_at_the_restored_images(self):
        fixture = self.fixture()
        mg.run_unfreeze(**fixture["drivers"])
        override = fixture["root"] / "pinned-images-override.yml"
        self.assertTrue(override.is_file())
        text = override.read_text(encoding="utf-8")
        self.assertIn("image: sha256:mega2", text)
        self.assertIn("image: sha256:redis", text)
        self.assertIn("pull_policy: never", text)
        self.assertNotIn(":latest", text)
        self.assertEqual(stat.S_IMODE(override.stat().st_mode), 0o600)
        self.assertEqual(fixture["docker"].tags["mega2-active/mega2/mega2:current"], "sha256:mega2")
        self.assertEqual(fixture["docker"].tags["mega2-active/mega2/redis:current"], "sha256:redis")
        self.assertFalse([argv for argv in fixture["docker"].calls if ":latest" in " ".join(argv)])
        compose_calls = [argv for argv in fixture["docker"].calls if argv and argv[0] == "compose"]
        self.assertTrue(compose_calls)
        for argv in compose_calls:
            self.assertIn("-f", argv)
            self.assertTrue(argv[-1] in ("mega2", "redis"))
            self.assertNotIn("cid-", " ".join(argv))
        drain_sql = [sql for sql, _params in fixture["drivers"]["pg"].queries if "pg_terminate_backend" in sql]
        self.assertEqual(len(drain_sql), 1)
        self.assertIn("datname = ANY(%s)", drain_sql[0])
        self.assertIn("usename = ANY(%s)", drain_sql[0])
        self.assertIn("pid <> pg_backend_pid()", drain_sql[0])
        self.assertFalse([statement for statement in fixture["drivers"]["pg"].executed if "postgres" in statement])

    def test_dl93_unfreeze_cli_is_open_and_revoke_receipt_stays_closed(self):
        self.assertTrue(mg.migrate_gate_state()["migrate unfreeze"])
        self.assertFalse(mg.migrate_gate_state()["migrate export"])
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(mg.migrate_cli(["unfreeze"], out=out, err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_DRIVERS_REQUIRED")
        err = io.StringIO()
        self.assertEqual(mg.migrate_cli(["unfreeze", "--revoke-receipt", "/tmp/receipt.json"], out=out, err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED")
        err = io.StringIO()
        self.assertEqual(mg.migrate_cli(["export", "--intent=cutover"], out=out, err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_CUTOVER_NOT_YET_ENABLED")

    def test_dl93_unfreeze_cli_runs_with_wired_drivers(self):
        fixture = self.fixture()
        out, err = io.StringIO(), io.StringIO()
        code = mg.migrate_cli(["unfreeze"], drivers=fixture["drivers"], out=out, err=err)
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["steps"]["generation"], 4)
        self.assertEqual(err.getvalue(), "")

    def test_dl93_open_connect_refuses_before_generation_or_residue_cleanup(self):
        fixture = self.fixture()
        fixture["drivers"]["pg"] = FakePg([
            ("has_database_privilege(r.rolname, %s, 'CONNECT') AS ok",
             lambda sql, params: [{"role": role, "ok": True} for role in params[1]]),
            ("pg_terminate_backend", [{"pg_terminate_backend": 11}]),
            ("FROM pg_prepared_xacts", [{"pending": 0}]),
        ])
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.run_unfreeze(**fixture["drivers"])
        self.assertEqual(ctx.exception.code, "EXTERNAL_PG_CONNECT_STILL_OPEN")
        manifest = json.loads((fixture["root"] / "deployment-manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["generation"], 3)
        self.assertTrue(mg.freeze_state_path(fixture["root"]).is_file())
        self.assertFalse((fixture["root"] / "pinned-images-override.yml").exists())

    def test_dl93_latest_image_id_refuses_without_rewriting_shared_tags(self):
        fixture = self.fixture()
        document = mg.read_pre_freeze_state(fixture["root"])
        document["services"]["mega2"]["image_id"] = "mega2:latest"
        mg.write_pre_freeze_state(fixture["root"], document)
        fixture["docker"].images.add("mega2:latest")
        fixture["docker"].containers["mega2"]["Image"] = "mega2:latest"
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.run_unfreeze(**fixture["drivers"])
        self.assertEqual(ctx.exception.code, "SHARED_LATEST_MUTATION")
        self.assertFalse((fixture["root"] / "pinned-images-override.yml").exists())
        self.assertFalse([argv for argv in fixture["docker"].calls if argv and argv[0] == "tag" and ":latest" in argv[-1]])
        manifest = json.loads((fixture["root"] / "deployment-manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["generation"], 3)

    def test_dl93_pinned_override_ignores_a_planted_fixed_tmp_symlink(self):
        fixture = self.fixture()
        victim = fixture["root"] / "victim.txt"
        victim.write_text("keep-me", encoding="utf-8")
        planted = fixture["root"] / "pinned-images-override.yml.tmp"
        planted.symlink_to(victim)
        mg.run_unfreeze(**fixture["drivers"])
        self.assertEqual(victim.read_text(encoding="utf-8"), "keep-me")
        leftovers = [path.name for path in fixture["root"].iterdir() if path.name.endswith(".tmp") and path.name != planted.name]
        self.assertEqual(leftovers, [])
        self.assertTrue(planted.is_symlink())


class MigrateCliEntryTests(unittest.TestCase):
    """GC-06: migrate helpers are reached from the real installer CLI."""

    def test_dl93_deploy_local_migrate_export_is_wired(self):
        script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        proc = subprocess.run(
            [str(script), *["migrate", "export", "--intent=cutover"]],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 78)
        self.assertIn("MIGRATE_CUTOVER_NOT_YET_ENABLED", proc.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)
        drill = subprocess.run(
            [str(script), *["migrate", "export", "--intent=drill"]],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(drill.returncode, 2)
        self.assertIn("DRILL_CONSISTENT_SOURCE_REQUIRED", drill.stderr)

    def test_dl93_deploy_local_migrate_unfreeze_is_wired(self):
        script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        proc = subprocess.run(
            [str(script), *["migrate", "unfreeze"]],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 78)
        self.assertIn("MIGRATE_UNFREEZE_NOT_YET_ENABLED", proc.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)
        self.assertNotIn("MIGRATE_DRIVERS_REQUIRED", proc.stderr)

    def test_dl93_deploy_local_migrate_revoke_receipt_stays_gated(self):
        script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        proc = subprocess.run(
            [str(script), *["migrate", "unfreeze", "--revoke-receipt", "/tmp/receipt.json"]],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 78)
        self.assertIn("MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED", proc.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)
