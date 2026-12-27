"""DL-93: pinned-images refresh, generation +1 / Class B +0, residue cleanup and the opened unfreeze CLI."""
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


# Immutable 64-hex image ids (the settled cutover pin check refuses short ids).
IMAGE_ID_AAA = "sha256:" + "a" * 64
IMAGE_ID_REDIS = "sha256:" + "2" * 64
IMAGE_ID_MEGA2 = "sha256:" + "1" * 64


def container_doc(name, image_id=IMAGE_ID_AAA, running=True, policy="unless-stopped"):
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




def pg_answers(*, connect_open=False):
    def connected(sql, params):
        return [{"role": role, "ok": connect_open} for role in params[1]]

    def datacl(sql, params):
        name = params[0]
        if name == "mega2":
            return [{"datname": "mega2", "datacl": ["mega2_app=c/postgres"]}]
        return [{"datname": name, "datacl": None}]

    return [
        ("has_database_privilege(r.rolname, %s, 'CONNECT') AS ok", connected),
        ("pg_terminate_backend", [{"pg_terminate_backend": True}]),
        ("FROM pg_prepared_xacts", [{"pending": 0}]),
        ("SELECT datname, datacl FROM pg_database WHERE datname = %s", datacl),
        (mg.UNRELATED_INSTANCE_SQL, [{"system_identifier": "7300000000000000001"}]),
    ]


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


def completed_dumps(root, databases):
    """The dump record a finished Phase 1 hands to the seal."""
    dumps = []
    for database in databases:
        path = Path(str(root)) / ("%s.dump" % database)
        path.write_bytes(b"PGDMP-custom-format")
        dumps.append({"database": database, "dump": str(path)})
    return {"dumps": dumps}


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
            "image_id": IMAGE_ID_AAA,
            "repo_digests": ["mega2@" + IMAGE_ID_AAA],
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
            "image_id": IMAGE_ID_MEGA2, "repo_digests": ["mega2@" + IMAGE_ID_MEGA2],
            "rollback_tag": mg.freeze_rollback_tag("tx-1", "mega2"), "rendered_compose_sha256": RENDERED_COMPOSE_SHA256,
            "was_running": True, "restart_policy": "unless-stopped", "max_retry_count": 0,
        },
        "redis": {
            "service": "redis", "existed": True, "cid": "cid-redis", "image_ref": "redis:latest",
            "image_id": IMAGE_ID_REDIS, "repo_digests": ["redis@" + IMAGE_ID_REDIS],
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
    """Records every argv; compose creates the project-qualified rebuilt container."""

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
        self.fail_rm = set()

    def run(self, *argv):
        if len(argv) == 1 and isinstance(argv[0], (list, tuple)):
            argv = argv[0]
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
            if argv[2] in self.fail_rm:
                return 1, "", "busy"
            self.tags.pop(argv[2], None)
            self.images.discard(argv[2])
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
                project = argv[argv.index("-p") + 1] if "-p" in argv else "mega2"
                for name in names:
                    source = self.containers.get(name)
                    if source is None:
                        return 1, "", "unknown compose service: %s" % name
                    image_id = self.compose_image or source.get("Image")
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
            return 0, "", ""
        if command in ("rm", "exec", "volume", "ps"):
            return 0, "", ""
        return 1, "", "unsupported command: %s" % command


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


class VolumeHost:
    """LVM state that follows `lvchange`; every other command succeeds quietly."""

    def __init__(self, volumes):
        self.volumes = dict(volumes)
        self.readonly = set()

    def run(self, argv):
        argv = [str(part) for part in argv]
        target = argv[-1]
        if argv[0] == "lvs":
            return 0, "%s -%si-a-----\n" % (self.volumes[target], "r" if target in self.readonly else "w"), ""
        if argv[0] == "blockdev":
            return 0, "%d\n" % (target in self.readonly), ""
        if argv[0] == "lvchange":
            self.readonly.discard(target) if "rw" in argv else self.readonly.add(target)
        if "DropInPaths" in argv:
            return 0, "DropInPaths=\n", ""
        return 0, "", ""


class FakeHost:
    def __init__(self, answers=None):
        self.answers = list(answers or [])
        self.calls = []
        self.lv_writable = False

    def run(self, argv):
        argv = [str(part) for part in argv]
        self.calls.append(argv)
        joined = " ".join(argv)
        for needle, result in self.answers:
            if needle in joined:
                return result(argv) if callable(result) else result
        if argv[:2] == ["lvchange", "--permission"]:
            self.lv_writable = argv[2] == "rw"
            return 0, "", ""
        if argv[:1] == ["lvs"] and "lv_uuid,lv_attr" in argv:
            attr = "-wi-a-----" if self.lv_writable else "-ri-a-----"
            return 0, "uuid-1 %s\n" % attr, ""
        if argv[:1] == ["lvs"] and "lv_attr" in argv:
            return 0, ("-wi-a-----" if self.lv_writable else "-ri-a-----") + "\n", ""
        if argv[:1] == ["blockdev"]:
            return 0, ("0" if self.lv_writable else "1") + "\n", ""
        if argv[:1] == ["mount"] or argv[:1] == ["/sbin/mount"]:
            return 0, "", ""
        if argv[:2] == ["systemctl", "daemon-reload"]:
            return 0, "", ""
        if argv[:2] == ["systemctl", "show"]:
            return 0, "DropInPaths=\n", ""
        return 1, "", "unsupported host command: %s" % joined

    def argvs(self):
        return [" ".join(argv) for argv in self.calls]


class UnfreezeGenerationAndUnlockTests(TempRootMixin, unittest.TestCase):
    """DL-93: pinned refresh, generation +1 / Class B +0, residue and the unlocked CLI."""

    def fixture(self, *, challenge_state="cutover-frozen", host_steps=False, root=None, local_only=False,
                **manifest_overrides):
        self._local_authority_dir = None  # each fixture is its own deployment
        overrides = {"challenge_state": challenge_state}
        overrides.update(manifest_overrides)
        if root is None:
            root = self.make_root(**overrides)
        else:
            write_manifest(root, **overrides)
        document = freeze_document()
        if local_only:
            document["external_pg_lock_state"] = {
                "no_external_pg": True, "apply_order": [], "databases": {}, "lock_phase": "no-external-pg",
            }
        host = FakeHost()
        if host_steps:
            self._install_host_steps(root, document)
        # The settled residual-fence check owns a pre-freeze record only when
        # op/project/authority_root match; export stamps the fence identity.
        document["op"] = "migrate_export"
        document["authority_root"] = str(root)
        mg.write_pre_freeze_state(root, document)
        mg.write_freeze_rollback_compose(root, document["services"], "tx-1")
        for tag in document["rollback_tags"].values():
            pass
        br.write_private_file(root / mg.STORAGE_FENCE_VERIFIED_NAME,
                              json.dumps({"schema": mg.STORAGE_FENCE_SCHEMA, "storage_fence_verified": True}))
        inner = FakeDocker(
            containers={"mega2": container_doc("mega2", image_id=IMAGE_ID_MEGA2),
                        "redis": container_doc("redis", image_id=IMAGE_ID_REDIS, policy="no")},
            images={IMAGE_ID_MEGA2, IMAGE_ID_REDIS,
                    mg.freeze_rollback_tag("tx-1", "mega2"), mg.freeze_rollback_tag("tx-1", "redis")},
        )
        docker = provision_write_authority(
            self, root, overrides.get("deployment_id", "dep-0001"), inner=inner,
        )
        drivers = {
            "manifest_path": root / "deployment-manifest.json",
            "authority_root": str(root),
            "docker": docker,
            "pg": FakePg(pg_answers()),
            "tx_id": "tx-1",
            "managed_roles": list(MANAGED_ROLES),
            "host": host,
            "project": "mega2",
            "unrelated_db": UNRELATED_DB,
            "unrelated_pg": UnrelatedPg(),
            "rendered_compose": write_rendered_compose(root),
        }
        return {"root": root, "document": document, "docker": docker, "host": host, "drivers": drivers}

    def _install_host_steps(self, root, document):
        mount = root / "mnt"
        src = mount / "data"
        src.mkdir(parents=True)
        (src / ".mega2-owner-tx-1").write_text("owner\n", encoding="utf-8")
        (src / "payload").write_text("data\n", encoding="utf-8")
        os.chmod(src, 0o755)
        os.chmod(src / "payload", 0o644)
        frozen = mount / ".mega2-frozen-tx-1-data"
        os.rename(src, frozen)
        renamed = [{"src": str(src), "frozen": str(frozen), "owner_markers": [".mega2-owner-tx-1"]}]
        seal = mg.seal_frozen_groups(renamed)
        document["renamed"] = renamed
        document["sealed_modes"] = seal["modes"]
        document["sealed"] = True
        document["mount_groups"] = {str(mount): ["data"]}
        document["lvm"] = {"lv_path": "/dev/vg/mega2", "lv_uuid": "uuid-1"}
        systemd_dir = root / "systemd"
        dropin_dir = systemd_dir / "mega2.service.d"
        dropin_dir.mkdir(parents=True)
        dropin = dropin_dir / "99-mega2-freeze.conf"
        dropin.write_text("[Unit]\n", encoding="utf-8")
        document["systemd"] = {
            "dropin_path": str(dropin),
            "dropin_dir": str(dropin_dir),
            "frozen_unit_sha256": mg.file_digest(dropin),
            "dropin_written_by_mega2": True,
            "dropin_dir_created_by_mega2": True,
            "systemd_dir": str(systemd_dir),
            "unit_name": "mega2.service",
        }
        fstab = root / "fstab"
        # The owned row is the one Stage 1 wrote (options "ro"); restore removes it.
        fstab.write_text("/dev/foreign /foreign ext4 defaults 0 0\n/dev/vg/mega2 %s ext4 ro 0 0\n" % mount,
                         encoding="utf-8")
        document["fstab"] = {
            "path": str(fstab),
            "owned_entries": [{"source": "/dev/vg/mega2", "mount_point": str(mount)}],
            "created_by_mega2": False,
        }
        document["_paths"] = {"src": str(src), "frozen": str(frozen), "fstab": str(fstab), "dropin": str(dropin)}

    def test_dl93_run_unfreeze_bumps_the_generation_once_and_clears_the_freeze(self):
        fixture = self.fixture()
        result = mg.run_unfreeze(**fixture["drivers"])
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

    def test_dl93_class_b_manifest_state_keeps_the_generation_delta_zero(self):
        fixture = self.fixture(challenge_state="freezing_failed")
        result = mg.run_unfreeze(**fixture["drivers"])
        self.assertFalse(result["steps"]["bumped"])
        manifest = json.loads((fixture["root"] / "deployment-manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["generation"], 3)
        self.assertEqual(manifest["challenge_state"], "clean")

    def test_dl93_class_b_freeze_stage_keeps_the_generation_delta_zero(self):
        fixture = self.fixture()
        mg.record_freezing_failed(fixture["root"], fixture["document"], "stage1:failure")
        result = mg.run_unfreeze(**fixture["drivers"])
        self.assertFalse(result["steps"]["bumped"])
        manifest = json.loads((fixture["root"] / "deployment-manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["generation"], 3)
        self.assertEqual(manifest["challenge_state"], "clean")

    def test_dl93_caller_cannot_override_the_persisted_generation_rule(self):
        fixture = self.fixture(challenge_state="freezing_failed")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.run_unfreeze(**dict(fixture["drivers"], bump_generation=True))
        self.assertEqual(ctx.exception.code, "UNFREEZE_GENERATION_OVERRIDE")
        manifest = json.loads((fixture["root"] / "deployment-manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["generation"], 3)

    def test_dl93_class_b_unfreeze_keeps_the_generation_delta_zero(self):
        # Class B is a persisted freezing_failed record; an explicit flag that agrees
        # with the derived rule is accepted (a disagreeing one is refused, see above).
        fixture = self.fixture()
        mg.record_freezing_failed(fixture["root"], fixture["document"], "stage1:failure")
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
        # The override pins the project-exclusive :current tags, which point at the restored ids.
        self.assertIn("image: mega2-active/mega2/mega2:current", text)
        self.assertIn("image: mega2-active/mega2/redis:current", text)
        self.assertIn("pull_policy: never", text)
        self.assertNotIn(":latest", text)
        self.assertEqual(stat.S_IMODE(override.stat().st_mode), 0o600)
        self.assertEqual(fixture["docker"].tags["mega2-active/mega2/mega2:current"], IMAGE_ID_MEGA2)
        self.assertEqual(fixture["docker"].tags["mega2-active/mega2/redis:current"], IMAGE_ID_REDIS)
        self.assertFalse([argv for argv in fixture["docker"].calls if ":latest" in " ".join(argv)])
        self.assertTrue([sql for sql in fixture["drivers"]["pg"].executed if sql.startswith("GRANT CONNECT")])
        self.assertFalse([statement for statement in fixture["drivers"]["pg"].executed if "postgres" in statement])

    def test_dl93_full_sequence_runs_lvm_dropin_fstab_remount_posix_and_rename(self):
        fixture = self.fixture(host_steps=True)
        paths = fixture["document"]["_paths"]
        result = mg.run_unfreeze(**fixture["drivers"])
        self.assertTrue(result["ok"])
        self.assertIn("lvchange --permission rw /dev/vg/mega2", fixture["host"].argvs())
        self.assertIn("systemctl daemon-reload", fixture["host"].argvs())
        self.assertTrue(any(line.startswith("mount -o remount,rw ") for line in fixture["host"].argvs()))
        self.assertFalse(Path(paths["dropin"]).exists())
        fstab = Path(paths["fstab"]).read_text(encoding="utf-8")
        self.assertIn("/dev/foreign /foreign", fstab)
        self.assertNotIn("/dev/vg/mega2", fstab)
        self.assertTrue(Path(paths["src"]).is_dir())
        self.assertFalse(Path(paths["frozen"]).exists())
        self.assertTrue((Path(paths["src"]) / ".mega2-owner-tx-1").is_file())
        self.assertEqual(stat.S_IMODE(Path(paths["src"]).stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE((Path(paths["src"]) / "payload").stat().st_mode), 0o644)

    def test_dl93_granted_freeze_refuses_before_any_restore(self):
        fixture = self.fixture(active_grant={"receipt": "r1"})
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.run_unfreeze(**fixture["drivers"])
        self.assertEqual(ctx.exception.code, "AUTHORITY_STATE_BLOCKED")
        manifest = json.loads((fixture["root"] / "deployment-manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["generation"], 3)
        self.assertTrue(mg.freeze_state_path(fixture["root"]).is_file())
        self.assertFalse(fixture["docker"].calls)

    def test_dl93_seal_persists_modes_onto_the_freeze_state(self):
        fixture = self.fixture(host_steps=True)
        document = mg.read_pre_freeze_state(fixture["root"])
        document.pop("sealed_modes", None)
        document["sealed"] = False
        mg.write_pre_freeze_state(fixture["root"], document)
        frozen = Path(document["renamed"][0]["frozen"])
        os.chmod(frozen, 0o755)
        os.chmod(frozen / "payload", 0o644)
        os.chmod(frozen / ".mega2-owner-tx-1", 0o644)
        frozen = str(frozen)
        mg.export_identity_and_seal(
            pg=Mst2IdentityPg(),
            managed_dbs=list(MANAGED_DBS),
            dump_result=completed_dumps(fixture["root"], MANAGED_DBS),
            renamed=document["renamed"],
            identity_path=fixture["root"] / br.PG_IDENTITY_FILE,
        )
        stored = mg.read_pre_freeze_state(fixture["root"])
        self.assertTrue(stored.get("sealed"))
        self.assertIn(frozen, stored.get("sealed_modes") or {})
        result = mg.run_unfreeze(**fixture["drivers"])
        self.assertTrue(result["ok"])
        src = Path(document["renamed"][0]["src"])
        self.assertEqual(stat.S_IMODE(src.stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE((src / "payload").stat().st_mode), 0o644)

    def test_dl93_sealed_group_without_recorded_modes_refuses(self):
        fixture = self.fixture(host_steps=True)
        document = mg.read_pre_freeze_state(fixture["root"])
        document.pop("sealed_modes", None)
        document["sealed"] = True
        mg.write_pre_freeze_state(fixture["root"], document)
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.run_unfreeze(**fixture["drivers"])
        self.assertEqual(ctx.exception.code, "SEALED_MODES_MISSING")
        manifest = json.loads((fixture["root"] / "deployment-manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["generation"], 3)

    def test_dl93_unfreeze_cli_module_and_revoke_receipt_are_open_post_127(self):
        gates = mg.migrate_gate_state()
        self.assertTrue(gates["migrate unfreeze"])
        self.assertTrue(gates["migrate unfreeze revoke-receipt"])
        self.assertTrue(gates["migrate export"])
        self.assertTrue(gates["migrate export cutover"])
        missing = self.make_root() / "missing-receipt.json"
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(mg.migrate_cli(["unfreeze"], out=out, err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_DRIVERS_REQUIRED")
        err = io.StringIO()
        self.assertEqual(mg.migrate_cli(["unfreeze", "--revoke-receipt", str(missing)], out=out, err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "REVOKE_RECEIPT_REQUIRED")
        self.assertNotIn("MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED", err.getvalue())
        self.assertFalse(missing.exists())
        err = io.StringIO()
        self.assertEqual(mg.migrate_cli(["export", "--intent=cutover"], out=out, err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "CUTOVER_BUNDLE_REQUIRED")
        self.assertNotIn("NOT_YET_ENABLED", err.getvalue())
        self.assertEqual(out.getvalue(), "")
        # The closed-gate mapping is still the one each entry refuses with when its flag is off.
        with mock.patch.object(mg, "MIGRATE_REVOKE_RECEIPT_CLI_OPEN", False):
            err = io.StringIO()
            self.assertEqual(mg.migrate_cli(["unfreeze", "--revoke-receipt", str(missing)], out=out, err=err), 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED")
        with mock.patch.object(mg, "MIGRATE_CUTOVER_EXPORT_CLI_OPEN", False):
            err = io.StringIO()
            self.assertEqual(mg.migrate_cli(["export", "--intent=cutover"], out=out, err=err), 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_CUTOVER_NOT_YET_ENABLED")

    def test_dl93_unfreeze_cli_is_open_and_revoke_receipt_is_open_post_127(self):
        gates = mg.migrate_gate_state()
        self.assertTrue(gates["migrate unfreeze"])
        self.assertTrue(gates["migrate export"])
        self.assertFalse(gates["migrate cutover"])
        missing = self.make_root() / "missing-receipt.json"
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(mg.migrate_cli(["unfreeze"], out=out, err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_DRIVERS_REQUIRED")
        self.assertNotIn("MIGRATE_UNFREEZE_NOT_YET_ENABLED", err.getvalue())
        err = io.StringIO()
        self.assertEqual(mg.migrate_cli(["unfreeze", "--revoke-receipt", str(missing)], out=out, err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "REVOKE_RECEIPT_REQUIRED")
        err = io.StringIO()
        self.assertEqual(mg.migrate_cli(["export", "--intent=drill"], out=out, err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "DRILL_CONSISTENT_SOURCE_REQUIRED")
        self.assertNotIn("MIGRATE_EXPORT_NOT_YET_ENABLED", err.getvalue())
        self.assertEqual(out.getvalue(), "")
        with mock.patch.object(mg, "MIGRATE_UNFREEZE_CLI_OPEN", False):
            err = io.StringIO()
            self.assertEqual(mg.migrate_cli(["unfreeze"], out=out, err=err), 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_UNFREEZE_NOT_YET_ENABLED")
        with mock.patch.object(mg, "MIGRATE_DRILL_EXPORT_CLI_OPEN", False):
            err = io.StringIO()
            self.assertEqual(mg.migrate_cli(["export", "--intent=drill"], out=out, err=err), 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_EXPORT_NOT_YET_ENABLED")

    def test_dl93_unfreeze_cli_runs_with_wired_drivers(self):
        fixture = self.fixture()
        out, err = io.StringIO(), io.StringIO()
        code = mg.migrate_cli(["unfreeze"], drivers=fixture["drivers"], out=out, err=err)
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["steps"]["generation"], 4)
        self.assertEqual(err.getvalue(), "")

    def test_dl93_local_only_freeze_recovers_without_a_postgresql_session(self):
        for state, generation in (("cutover-frozen", 4), ("freezing_failed", 3)):
            fixture = self.fixture(challenge_state=state, host_steps=True, local_only=True)
            fixture["drivers"].update({"pg": None, "managed_roles": (), "unrelated_db": None, "unrelated_pg": None})
            result = mg.run_unfreeze(**fixture["drivers"])
            self.assertEqual(result["steps"]["pg"], {"skipped": "no_external_pg"})
            self.assertEqual(result["steps"]["generation"], generation)
            self.assertTrue(result["steps"]["services"])
            self.assertFalse(mg.freeze_state_path(fixture["root"]).exists())

    def test_dl93_invalid_pg_scope_is_refused_before_any_storage_effect(self):
        for change, code in (
            ({"unrelated_pg": None}, "EXTERNAL_PG_UNRELATED_DB_MISSING"),
            ({"unrelated_db": "mega2", "unrelated_pg": UnrelatedPg("mega2")}, "EXTERNAL_PG_UNRELATED_TOUCHED"),
            ({"unrelated_pg": UnrelatedPg(fail_after=0)}, "EXTERNAL_PG_UNRELATED_DB_WRITE_FAILED"),
            ({"unrelated_pg": UnrelatedPg(instance="1")}, "EXTERNAL_PG_UNRELATED_DB_MISSING"),
            ({"managed_roles": []}, "EXTERNAL_PG_ROLES_MISSING"),
            ({"pg": None}, "EXTERNAL_PG_UNREACHABLE"),
        ):
            fixture = self.fixture(host_steps=True)
            before = mg.freeze_state_path(fixture["root"]).read_bytes()
            fixture["drivers"].update(change)
            with self.assertRaises(mg.MigrateError) as ctx:
                mg.run_unfreeze(**fixture["drivers"])
            self.assertEqual(ctx.exception.code, code)
            self.assertEqual(fixture["host"].calls, [])
            if fixture["drivers"]["pg"] is not None:
                self.assertEqual(fixture["drivers"]["pg"].executed, [])
            self.assertEqual(mg.freeze_state_path(fixture["root"]).read_bytes(), before)

    def test_dl93_public_unfreeze_wires_production_drivers_and_retries_with_one_bump(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        root = Path(holder.name) / "secrets" / "mega2"
        root.mkdir(parents=True, mode=0o700)
        fixture = self.fixture(root=root)
        sessions = []

        def psql(dsn, *, database=None, psql="psql"):
            session = UnrelatedPg(database) if database == UNRELATED_DB else FakePg(pg_answers())
            sessions.append((dsn, database, session))
            return session

        env = {"MEGA2_DEPLOY_DIR": holder.name, "MEGA2_PG_DSN": "postgresql://admin@db/postgres",
               "MEGA2_UNRELATED_DB": UNRELATED_DB, "MEGA2_PROJECT": "mega2"}
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(mg, "PsqlPg", psql), \
                mock.patch.object(mg, "HostCommandDriver", FakeHost), \
                mock.patch.object(mg, "DockerListDriver", lambda: fixture["docker"]):
            with mock.patch.object(mg, "cleanup_freeze_residue",
                                   side_effect=mg.MigrateError("ROLLBACK_TAG_CLEANUP_FAILED", "injected")):
                self.assertEqual(mg.migrate_cli(["unfreeze"], out=out, err=err), 2)
            self.assertIn("ROLLBACK_TAG_CLEANUP_FAILED", err.getvalue())
            self.assertEqual(json.loads((root / "deployment-manifest.json").read_text())["generation"], 4)
            err = io.StringIO()
            self.assertEqual(mg.migrate_cli(["unfreeze"], out=out, err=err), 0, err.getvalue())
            again = io.StringIO()
            self.assertEqual(mg.migrate_cli(["unfreeze"], out=out, err=again), 2)
        self.assertIn("MIGRATE_DRIVERS_REQUIRED", again.getvalue())
        manifest = json.loads((root / "deployment-manifest.json").read_text(encoding="utf-8"))
        self.assertEqual((manifest["generation"], manifest["challenge_state"]), (4, "clean"))
        self.assertEqual({(dsn, database) for dsn, database, _session in sessions},
                         {("postgresql://admin@db/postgres", "postgres"),
                          ("postgresql://admin@db/postgres", UNRELATED_DB)})
        revokes = [sql for _dsn, database, session in sessions if database == "postgres"
                   for sql in session.executed if sql.startswith("REVOKE CONNECT") and "FROM PUBLIC, " in sql]
        # The preimage roles come from the persisted freeze, not from an option.
        self.assertEqual(len(revokes), 2)
        self.assertTrue(all('"mega2_app"' in sql for sql in revokes))

    def test_dl93_public_unfreeze_needs_a_dsn_and_an_unrelated_database(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        root = Path(holder.name) / "secrets" / "mega2"
        root.mkdir(parents=True, mode=0o700)
        self.fixture(root=root)
        env = {"MEGA2_DEPLOY_DIR": holder.name}
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.production_unfreeze_drivers(env=env)
        self.assertEqual(ctx.exception.code, "EXTERNAL_PG_UNREACHABLE")
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.production_unfreeze_drivers(env=dict(env, MEGA2_PG_DSN="host=/run/postgresql"))
        self.assertEqual(ctx.exception.code, "EXTERNAL_PG_UNRELATED_DB_MISSING")

    def test_dl145_every_stage1_dropin_is_removed_and_its_preimage_returned(self):
        fixture = self.fixture(host_steps=True)
        document = mg.read_pre_freeze_state(fixture["root"])
        document["systemd"] = {}
        etc = fixture["root"] / "etc-systemd"
        etc.mkdir()
        operator = etc / "srv-b.mount.d" / mg.FREEZE_DROPIN_NAME
        operator.parent.mkdir()
        operator.write_text("[Mount]\nOptions=noatime,OPERATOR\n", encoding="utf-8")
        with mock.patch.object(mg, "_system_layer_path", lambda _layers: str(etc)):
            for unit in ("srv-a.mount", "srv-b.mount"):
                record = mg.install_freeze_dropin(
                    unit, options="rw,noatime",
                    before_publish=lambda item: mg._journal_native_dropins(fixture["root"], document, [item]),
                )
                mg._journal_native_dropins(fixture["root"], document, [record], published=True)
                # A rerun sees Mega2's own drop-in and keeps the first preimage.
                mg.install_freeze_dropin(
                    unit, options="rw,noatime",
                    before_publish=lambda item: mg._journal_native_dropins(fixture["root"], document, [item]),
                )
        self.assertEqual(operator.read_text(encoding="utf-8"), "[Mount]\nOptions=ro,noatime\n")
        failing = FakeHost(answers=[("DropInPaths", (0, "DropInPaths=%s\n" % operator, ""))])
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.run_unfreeze(**dict(fixture["drivers"], host=failing))
        self.assertEqual(ctx.exception.code, "UNIT_DROPIN_CONFLICT")
        self.assertEqual(json.loads((fixture["root"] / "deployment-manifest.json").read_text())["generation"], 3)
        result = mg.run_unfreeze(**fixture["drivers"])
        self.assertEqual([item["unit_name"] for item in result["steps"]["dropin"]], ["srv-a.mount", "srv-b.mount"])
        self.assertFalse((etc / "srv-a.mount.d").exists())
        self.assertEqual(operator.read_text(encoding="utf-8"), "[Mount]\nOptions=noatime,OPERATOR\n")

    def test_dl51_every_recorded_volume_is_switched_back(self):
        fixture = self.fixture(host_steps=True)
        document = mg.read_pre_freeze_state(fixture["root"])
        host = VolumeHost({"/dev/vg/a": "uuid-a", "/dev/vg/b": "uuid-b"})
        document["lvm"] = mg.record_freeze_volumes(
            [{"lv_path": "/dev/vg/a"}, {"lv_path": "/dev/vg/b"}], host=host,
        )
        mg.write_pre_freeze_state(fixture["root"], document)
        host.readonly.update({"/dev/vg/a", "/dev/vg/b"})
        with self.assertRaises(mg.MigrateError):
            mg.record_freeze_volumes([{"lv_path": "/dev/vg/a"}], host=host)
        result = mg.run_unfreeze(**dict(fixture["drivers"], host=host))
        self.assertEqual([item["lv_uuid"] for item in result["steps"]["lvm"]], ["uuid-a", "uuid-b"])
        self.assertEqual(host.readonly, set())

    def test_dl93_open_connect_refuses_before_generation_or_residue_cleanup(self):
        fixture = self.fixture(host_steps=True)
        fixture["drivers"]["pg"] = FakePg(pg_answers(connect_open=True))
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.run_unfreeze(**fixture["drivers"])
        self.assertEqual(ctx.exception.code, "EXTERNAL_PG_CONNECT_STILL_OPEN")
        manifest = json.loads((fixture["root"] / "deployment-manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["generation"], 3)
        self.assertTrue(mg.freeze_state_path(fixture["root"]).is_file())
        self.assertFalse((fixture["root"] / "pinned-images-override.yml").exists())
        fixture["drivers"]["pg"] = FakePg(pg_answers())
        result = mg.run_unfreeze(**fixture["drivers"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["steps"]["generation"], 4)

    def test_dl93_cleanup_failure_resumes_without_a_second_generation_bump(self):
        fixture = self.fixture()
        tag = mg.freeze_rollback_tag("tx-1", "mega2")
        fixture["docker"].fail_rm.add(tag)
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.run_unfreeze(**fixture["drivers"])
        self.assertEqual(ctx.exception.code, "ROLLBACK_TAG_CLEANUP_FAILED")
        manifest = json.loads((fixture["root"] / "deployment-manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["generation"], 4)
        self.assertEqual(manifest["challenge_state"], "clean")
        self.assertTrue(mg.freeze_state_path(fixture["root"]).is_file())
        fixture["docker"].fail_rm.clear()
        result = mg.run_unfreeze(**fixture["drivers"])
        self.assertTrue(result["ok"])
        self.assertTrue(result["resumed"])
        manifest = json.loads((fixture["root"] / "deployment-manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["generation"], 4)
        self.assertFalse(mg.freeze_state_path(fixture["root"]).exists())

    def test_dl93_missing_tag_map_still_removes_every_owned_rollback_tag(self):
        fixture = self.fixture()
        document = mg.read_pre_freeze_state(fixture["root"])
        document["rollback_tags"].pop("redis")
        mg.write_pre_freeze_state(fixture["root"], document)
        mg.run_unfreeze(**fixture["drivers"])
        removed = [argv[2] for argv in fixture["docker"].calls if argv[:2] == ["image", "rm"]]
        self.assertIn(mg.freeze_rollback_tag("tx-1", "redis"), removed)
        self.assertIn(mg.freeze_rollback_tag("tx-1", "mega2"), removed)

    def test_dl93_shared_tag_in_the_map_refuses_before_image_rm(self):
        fixture = self.fixture()
        document = mg.read_pre_freeze_state(fixture["root"])
        document["rollback_tags"]["redis"] = "redis:latest"
        mg.write_pre_freeze_state(fixture["root"], document)
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.run_unfreeze(**fixture["drivers"])
        self.assertIn(ctx.exception.code, ("ROLLBACK_TAG_MISMATCH", "SHARED_LATEST_MUTATION", "ROLLBACK_COMPOSE_DRIFT"))
        self.assertFalse([argv for argv in fixture["docker"].calls if argv[:2] == ["image", "rm"]])
        manifest = json.loads((fixture["root"] / "deployment-manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["generation"], 3)

    def test_dl93_helper_failure_returns_a_structured_command_error(self):
        fixture = self.fixture()

        def boom(docker, project, image_ids):
            raise br.BackupError("ACTIVE_TAG_FAILED", "cannot set active tag")

        original = br.reset_active_current_tags
        br.reset_active_current_tags = boom
        self.addCleanup(lambda: setattr(br, "reset_active_current_tags", original))
        out, err = io.StringIO(), io.StringIO()
        code = mg.migrate_cli(["unfreeze"], drivers=fixture["drivers"], out=out, err=err)
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "ACTIVE_TAG_FAILED")
        manifest = json.loads((fixture["root"] / "deployment-manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["generation"], 3)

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
        leftovers = [path.name for path in fixture["root"].iterdir()
                     if path.name.endswith(".tmp") and path.name != planted.name]
        self.assertEqual(leftovers, [])
        self.assertTrue(planted.is_symlink())

    def test_dl93_a_missing_or_drifted_deployment_compose_refuses_before_any_effect(self):
        for change, code in (
            (lambda path: path.unlink(), "ROLLBACK_RENDERED_COMPOSE_MISSING"),
            (lambda path: path.write_text("services: {}\n", encoding="utf-8"), "ROLLBACK_RENDERED_COMPOSE_DRIFT"),
        ):
            fixture = self.fixture(host_steps=True)
            before = mg.freeze_state_path(fixture["root"]).read_bytes()
            change(fixture["root"] / "deploy-local.compose.yml")
            with self.assertRaises(mg.MigrateError) as ctx:
                mg.run_unfreeze(**fixture["drivers"])
            self.assertEqual(ctx.exception.code, code)
            self.assertEqual(fixture["host"].calls, [])
            self.assertEqual(fixture["drivers"]["pg"].executed, [])
            self.assertEqual(mg.freeze_state_path(fixture["root"]).read_bytes(), before)

    def test_dl68_an_unrecorded_rename_is_found_on_disk_and_restored(self):
        fixture = self.fixture(host_steps=True)
        document = mg.read_pre_freeze_state(fixture["root"])
        entry = document["renamed"][0]
        frozen, src = Path(entry["frozen"]), Path(entry["src"])
        # A second planned bind whose rename never happened.
        later = src.with_name("rustfs")
        later.mkdir()
        document["planned_renames"] = [
            {"mount": str(src.parent), "src": str(src), "frozen": str(frozen), "ino": os.lstat(frozen).st_ino,
             "owner_markers": [".mega2-owner-tx-1"], "sibling_markers": []},
            {"mount": str(src.parent), "src": str(later), "frozen": str(src.with_name(".mega2-frozen-tx-1-rustfs")),
             "ino": os.lstat(later).st_ino, "owner_markers": [], "sibling_markers": []},
        ]
        document.pop("renamed")
        mg.write_pre_freeze_state(fixture["root"], document)
        result = mg.run_unfreeze(**fixture["drivers"])
        self.assertEqual([item["src"] for item in result["steps"]["rename"]["restored"]], [str(src)])
        self.assertTrue((src / "payload").is_file())
        self.assertEqual(stat.S_IMODE(src.stat().st_mode), 0o755)
        self.assertFalse(frozen.exists())
        self.assertTrue(later.is_dir())

    def test_dl68_a_planned_bind_that_is_gone_or_replaced_blocks_the_unfreeze(self):
        for change, code in (
            (lambda src, frozen: os.rename(frozen, frozen.with_name("elsewhere")), "STORAGE_FENCE_UNPROVABLE"),
            (lambda src, frozen: src.mkdir(), "UNFREEZE_RENAME_COLLISION"),
            (lambda src, frozen: (os.rename(frozen, frozen.with_name("elsewhere")), src.mkdir()),
             "STORAGE_FENCE_UNPROVABLE"),
        ):
            fixture = self.fixture(host_steps=True)
            document = mg.read_pre_freeze_state(fixture["root"])
            entry = document.pop("renamed")[0]
            frozen, src = Path(entry["frozen"]), Path(entry["src"])
            document["planned_renames"] = [
                {"mount": str(src.parent), "src": str(src), "frozen": str(frozen), "ino": os.lstat(frozen).st_ino}]
            mg.write_pre_freeze_state(fixture["root"], document)
            change(src, frozen)
            with self.assertRaises(mg.MigrateError) as ctx:
                mg.run_unfreeze(**fixture["drivers"])
            self.assertEqual(ctx.exception.code, code)
            self.assertEqual(fixture["host"].calls, [])
            self.assertTrue(mg.freeze_state_path(fixture["root"]).is_file())

    def test_dl93_stale_transaction_refuses_before_host_changes(self):
        fixture = self.fixture()
        with self.assertRaises(mg.MigrateError) as ctx:
            mg.run_unfreeze(**dict(fixture["drivers"], tx_id="tx-other"))
        self.assertEqual(ctx.exception.code, "AUTHORITY_CONFLICT")
        self.assertFalse(fixture["docker"].calls)


class MigrateCliEntryTests(unittest.TestCase):
    """GC-06: migrate helpers are reached from the real installer CLI."""

    def _run(self, args):
        script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        env = os.environ.copy()
        env["HOME"] = holder.name
        env["MEGA2_DEPLOY_DIR"] = holder.name
        return subprocess.run(
            [str(script), *args],
            capture_output=True, text=True, check=False, env=env,
        )

    def test_dl93_deploy_local_migrate_export_is_wired(self):
        proc = self._run(["migrate", "export", "--intent=cutover"])
        self.assertEqual(proc.returncode, 2)
        self.assertIn("CUTOVER_BUNDLE_REQUIRED", proc.stderr)
        self.assertNotIn("MIGRATE_CUTOVER_NOT_YET_ENABLED", proc.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)
        drill = self._run(["migrate", "export", "--intent=drill"])
        self.assertEqual(drill.returncode, 2)
        self.assertIn("DRILL_CONSISTENT_SOURCE_REQUIRED", drill.stderr)
        self.assertNotIn("MIGRATE_EXPORT_NOT_YET_ENABLED", drill.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", drill.stderr)

    def test_dl93_deploy_local_migrate_unfreeze_public_gate(self):
        proc = self._run(["migrate", "unfreeze"])
        self.assertEqual(proc.returncode, 2)
        self.assertIn("MIGRATE_DRIVERS_REQUIRED", proc.stderr)
        self.assertNotIn("MIGRATE_UNFREEZE_NOT_YET_ENABLED", proc.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)

    def test_dl93_deploy_local_migrate_unfreeze_is_wired(self):
        proc = self._run(["migrate", "unfreeze"])
        self.assertEqual(proc.returncode, 2)
        self.assertIn("MIGRATE_DRIVERS_REQUIRED", proc.stderr)
        self.assertNotIn("MIGRATE_UNFREEZE_NOT_YET_ENABLED", proc.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)
        self.assertEqual(proc.stdout, "")
        err = io.StringIO()
        with mock.patch.object(mg, "MIGRATE_UNFREEZE_CLI_OPEN", False):
            self.assertEqual(mg.migrate_cli(["unfreeze"], err=err), 2)
        self.assertIn("MIGRATE_UNFREEZE_NOT_YET_ENABLED", err.getvalue())
        self.assertNotIn("MIGRATE_DRIVERS_REQUIRED", err.getvalue())

    def test_dl93_deploy_local_migrate_revoke_receipt_is_open_post_127(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        missing = Path(holder.name) / "receipt.json"
        proc = self._run(["migrate", "unfreeze", "--revoke-receipt", str(missing)])
        self.assertEqual(proc.returncode, 2)
        self.assertIn("REVOKE_RECEIPT_REQUIRED", proc.stderr)
        self.assertNotIn("MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED", proc.stderr)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)
        self.assertFalse(missing.exists())
        err = io.StringIO()
        with mock.patch.object(mg, "MIGRATE_REVOKE_RECEIPT_CLI_OPEN", False):
            self.assertEqual(mg.migrate_cli(["unfreeze", "--revoke-receipt", str(missing)], err=err), 2)
        self.assertIn("MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED", err.getvalue())
