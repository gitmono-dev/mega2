"""DL-106: DEP-DL-07 identity rebind and the restart_policy/was_running subset."""
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import backup_restore as br

IDENTITY_DOC = {
    "schema": br.PG_IDENTITY_SCHEMA,
    "captured_at": "2026-12-17T00:00:00Z",
    "system_identifier": "7300000000000000001",
    "has_mst2_physical_identity_binding": True,
    "databases": {
        "project": {
            "datname": "project",
            "oid": 16391,
            "system_identifier": "7300000000000000001",
            "mst2_metadata_namespace": True,
            "mst2_metadata_family_identity": True,
            "has_mst2_physical_identity_binding": True,
        }
    },
}
IDENTITY_WITHOUT_BINDING = {
    "schema": br.PG_IDENTITY_SCHEMA,
    "captured_at": "2026-12-17T00:00:00Z",
    "system_identifier": "7300000000000000001",
    "has_mst2_physical_identity_binding": False,
    "databases": {
        "project": {
            "datname": "project",
            "oid": 16391,
            "system_identifier": "7300000000000000001",
            "mst2_metadata_namespace": False,
            "mst2_metadata_family_identity": False,
            "has_mst2_physical_identity_binding": False,
        }
    },
}

IMAGE = "sha256:1111111111111111111111111111111111111111111111111111111111111111"
REBIND_HELP = (
    "Usage: mega2 service rebind-storage-identity\n"
    "  --database-url-fd FD\n"
    "  --target-server-address HOST\n"
    "  --target-server-port PORT\n"
    "  --expected-identity-json JSON\n"
    "  --mode rebind|verify-only\n"
)
LOCK = {
    "apply_order": ["project"],
    "preimage": {"project": {"public_connect": True}},
}
DSN = b"postgresql://mega2:secret@127.0.0.1:15432/project\n"
DSN_FD4 = b"postgresql://mega2:other@127.0.0.1:15432/project\n"


def container_doc(name, image_id=IMAGE, running=True, policy="unless-stopped", retry=None):
    restart = {"Name": policy}
    if retry is not None:
        restart["MaximumRetryCount"] = retry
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
        "HostConfig": {"RestartPolicy": restart, "NetworkMode": "mega2_default"},
        "Mounts": [],
        "RestartCount": 0,
    }


class HostFd:
    """Install a readable DSN on a selected host descriptor and restore it later."""

    def __init__(self, fd, payload):
        self.fd = fd
        self.payload = payload
        self.saved = None
        self.originally_open = False
        self.path = None

    def __enter__(self):
        handle = tempfile.NamedTemporaryFile(prefix="dl106-dsn-", delete=False)
        handle.write(self.payload)
        handle.flush()
        handle.close()
        self.path = handle.name
        try:
            self.saved = os.dup(self.fd)
            self.originally_open = True
        except OSError:
            self.saved = None
            self.originally_open = False
        reader = os.open(self.path, os.O_RDONLY)
        try:
            if reader != self.fd:
                os.dup2(reader, self.fd)
        finally:
            if reader != self.fd:
                os.close(reader)
        return self

    def rewind(self):
        os.lseek(self.fd, 0, os.SEEK_SET)

    def __exit__(self, exc_type, exc, tb):
        if not self.originally_open:
            try:
                os.close(self.fd)
            except OSError:
                pass
        else:
            os.dup2(self.saved, self.fd)
            os.close(self.saved)
        if self.path:
            os.unlink(self.path)
        return False


class FakeDocker:
    def __init__(self, containers=None, images=None, events=None):
        self.containers = {name: json.loads(json.dumps(doc)) for name, doc in (containers or {}).items()}
        self.images = set(images or ())
        self.tags = {}
        self.calls = []
        self.started = []
        self.running_services = set()
        self.events = events if events is not None else []

    def run(self, argv):
        argv = [str(part) for part in argv]
        self.calls.append(argv)
        command = argv[0]
        if command == "inspect" and len(argv) == 2:
            if argv[1] in self.containers:
                return 0, json.dumps([self.containers[argv[1]]]), ""
            return 1, "", "no such container: %s" % argv[1]
        if command == "tag":
            self.tags[argv[2]] = argv[1]
            self.images.add(argv[1])
            return 0, "", ""
        if command == "update":
            name = argv[-1]
            spec = argv[1].split("=", 1)[1]
            policy, _, retry = spec.partition(":")
            restart = self.containers[name]["HostConfig"].setdefault("RestartPolicy", {})
            restart["Name"] = policy
            if retry:
                restart["MaximumRetryCount"] = int(retry)
            return 0, "", ""
        if command == "stop":
            state = self.containers[argv[-1]]["State"]
            state["Running"] = False
            state["Status"] = "exited"
            return 0, "", ""
        if command == "start":
            state = self.containers[argv[-1]]["State"]
            state["Running"] = True
            state["Status"] = "running"
            self.started.append(argv[-1])
            return 0, "", ""
        if command == "image" and argv[1] == "inspect":
            ref = argv[2]
            if ref in self.tags:
                return 0, json.dumps([{"Id": self.tags[ref]}]), ""
            if ref in self.images:
                return 0, json.dumps([{"Id": ref}]), ""
            return 1, "", "no such image"
        if command == "compose":
            if "up" in argv:
                self.events.append("clone-up")
                names = []
                skip_next = 0
                for token in argv[argv.index("up") + 1:]:
                    if skip_next:
                        skip_next -= 1
                        continue
                    if token == "--pull":
                        skip_next = 1
                        continue
                    if token.startswith("-"):
                        continue
                    names.append(token)
                if "--no-start" not in argv:
                    self.running_services.update(names)
                    for name in names:
                        if name in self.containers:
                            self.containers[name]["Id"] = "recreated-" + name
                            self.containers[name]["State"]["Running"] = True
                            self.containers[name]["State"]["Status"] = "running"
                else:
                    for name in names:
                        if name in self.containers:
                            self.containers[name]["Id"] = "recreated-" + name
                            self.containers[name]["State"]["Running"] = False
                            self.containers[name]["State"]["Status"] = "exited"
            if "ps" in argv:
                if "-f" not in argv:
                    return 1, "", "no configuration file"
                return 0, "\n".join(sorted(self.running_services)), ""
            if "down" in argv:
                self.running_services.clear()
            return 0, "", ""
        return 1, "", "unsupported command: %s" % command


class FakeRunner:
    def __init__(self, help_text=REBIND_HELP, rebind_rc=0, rebind_out=None, events=None):
        self.help_text = help_text
        self.rebind_rc = rebind_rc
        self.rebind_out = json.dumps({"rebound": True}) if rebind_out is None else rebind_out
        self.calls = []
        self.inputs = []
        self.events = events if events is not None else []

    def run(self, argv, input=None):
        argv = [str(part) for part in argv]
        self.calls.append(argv)
        self.inputs.append(input)
        if "--help" in argv:
            return 0, self.help_text, ""
        if "rebind-storage-identity" in argv:
            self.events.append("rebind")
            if not input:
                return 1, "", "missing database url"
            return self.rebind_rc, self.rebind_out, ""
        return 1, "", "unsupported"


class FakePg:
    def __init__(self, answers=None, database="project"):
        self.answers = list(answers or [])
        self.database = database
        self.queries = []
        self.executed = []

    def query(self, sql, params=()):
        self.queries.append((sql, tuple(params)))
        for needle, rows in self.answers:
            if needle in sql:
                return list(rows(sql, params) if callable(rows) else rows)
        return []

    def execute(self, sql, params=()):
        self.executed.append(sql)
        return 1


def oracle_answers(database="project", database_oid=16391, schema_oid=22001, embedded=None, present=True,
                   server_address="127.0.0.1/32", server_port=15432, family_present=True,
                   metadata_schema_oid=None):
    if embedded is None:
        embedded = schema_oid
    if metadata_schema_oid is None:
        metadata_schema_oid = schema_oid

    def current(sql, params):
        return [{"datname": database}]

    def namespace(sql, params):
        return [{"namespace_regclass": "mst2_metadata_namespace" if present else None}]

    def db_oid(sql, params):
        if database is not None and (not params or params[0] != database):
            return []
        return [{"oid": database_oid}]

    def schema(sql, params):
        return [{"oid": schema_oid}] if present else []

    def functiondef(sql, params):
        if not present:
            return []
        return [{"functiondef": "CREATE FUNCTION mst2_route_scope_valid(text) RETURNS boolean AS $$ SELECT n.core_schema_oid=%s $$" % embedded}]

    def family(sql, params):
        return [{"family_regclass": "mst2_metadata_family_identity" if family_present and present else None}]

    def binding(sql, params):
        if not present:
            return []
        return [{
            "database_oid": database_oid,
            "core_schema_oid": schema_oid,
            "metadata_schema_oid": metadata_schema_oid,
            "server_address": server_address,
            "server_port": server_port,
        }]

    def family_binding(sql, params):
        if not present or not family_present:
            return []
        return [{
            "singleton": 1,
            "namespace_uuid": "00000000-0000-0000-0000-000000000001",
            "storage_uuid": "storage-1",
            "core_schema_oid": schema_oid,
            "metadata_schema_oid": metadata_schema_oid,
            "family_identity": "v3-rooted-qualified-1",
        }]

    return [
        ("current_database", current),
        ("FROM pg_namespace", schema),
        ("to_regclass", lambda sql, params: family(sql, params) if params and params[0] == "mst2_metadata_family_identity" else namespace(sql, params)),
        ("FROM pg_database WHERE datname", db_oid),
        ("pg_get_functiondef", functiondef),
        ("FROM mst2_metadata_namespace", binding),
        ("FROM mst2_metadata_family_identity", family_binding),
    ]


def expected_oracle(database_oid=16391, schema_oid=22001, family_required=True):
    return {
        "database_oid": database_oid,
        "schema_oid": schema_oid,
        "embedded_oid": schema_oid,
        "metadata_schema_oid": schema_oid,
        "server_address": "127.0.0.1",
        "server_port": 15432,
        "family_required": family_required,
    }


def raw_archive(path, members):
    records = []
    for member in members:
        data = member.get("data", b"")
        records.append({
            "name": member["name"],
            "size": len(data),
            "mode": member.get("mode", 0o600),
            "sha256": hashlib.sha256(data).hexdigest(),
            "classification": member.get("classification", "payload"),
        })
    document = {
        "schema": br.ARCHIVE_SCHEMA,
        "bundle_kind": br.BUNDLE_KIND_BACKUP,
        "created_at": "2026-12-17T00:00:00Z",
        "members": records,
        "extra": {},
    }
    body = json.dumps(document, sort_keys=True).encode("utf-8")
    with tarfile.open(path, "w:gz") as archive:
        header = tarfile.TarInfo("manifest.json")
        header.size = len(body)
        header.mode = 0o600
        header.mtime = 0
        archive.addfile(header, io.BytesIO(body))
        for member in members:
            data = member.get("data", b"")
            info = tarfile.TarInfo(member["name"])
            info.mode = member.get("mode", 0o600)
            info.mtime = 0
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    os.chmod(path, 0o600)
    return Path(path)


def identity_archive(path, document=None, extra=()):
    payload = json.dumps(document or IDENTITY_DOC, sort_keys=True).encode("utf-8")
    members = [
        {
            "name": "provenance/" + br.AUTHORITY_ARTIFACT,
            "data": b'{"schema":"mega2.authority.v1"}',
            "mode": 0o400,
            "classification": br.PROVENANCE_ONLY,
        },
        {"name": "runtime/var-lib-mega2/data.bin", "data": b"payload-bytes", "mode": 0o600},
        {"name": br.PG_IDENTITY_ARCHIVE_MEMBER, "data": payload, "mode": 0o600},
    ]
    members.extend(extra)
    return raw_archive(path, members)


class CloneOutbox:
    def query(self, sql, params=()):
        if "cl_webhook_outbox" not in sql:
            return []
        return [{"id": 1, "state": "pending", "lease_epoch": 0, "attempt_count": 0, "updated_at": "t0"}]


class CloneTransport:
    def __call__(self, method, url, headers, body):
        path = "/" + url.split("://", 1)[-1].split("/", 1)[1]
        if path == "/api/v1/status" or path == "/api/v1/health":
            return {"status": 200, "body": b"{}"}
        if path == "/api/openapi.json":
            return {"status": 200, "body": json.dumps({"openapi": "3.0.1", "paths": {}}).encode("utf-8")}
        if path.startswith("/api/v1/repos"):
            return {"status": 200, "body": json.dumps({"items": []}).encode("utf-8")}
        if path.endswith("/project.git/info/refs?service=git-upload-pack"):
            payload = b"version 2\n"
            framed = ("%04x" % (len(payload) + 4)).encode("ascii") + payload
            body = framed + b"0000"
            return {"status": 200, "body": body}
        return {"status": 404, "body": b"{}"}


def clone_kwargs(tmp):
    return {
        "work_root": tmp,
        "images": {
            "mega2": IMAGE,
            "rustfs": "sha256:2222222222222222222222222222222222222222222222222222222222222222",
        },
        "promotable_root": Path(tmp) / "promotable",
        "plan": {
            "mode": "megaui", "access": "local",
            "features": {"traces": False, "oci": True, "artifacts": True},
            "targets": {"core": "http://127.0.0.1:9000"},
            "auth": {"token": "fixture-token"},
            "project": "project", "scope_prefix": "dltest-",
        },
        "transport": CloneTransport(),
        "pg": CloneOutbox(),
        "token": "dl106",
        "ready_interval": 0,
    }


class IdentityRebindTests(unittest.TestCase):
    def test_dl106_archive_identity_aborts_a_forged_document(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = identity_archive(Path(tmp) / "restore.tar.gz")
            document = br.read_archive_identity(archive)
            self.assertTrue(document["has_mst2_physical_identity_binding"])
            br.verify_archive_identity(document, IDENTITY_DOC)
            forged = json.loads(json.dumps(IDENTITY_DOC))
            forged["system_identifier"] = "7300000000000000999"
            with self.assertRaises(br.BackupError) as caught:
                br.verify_archive_identity(forged, IDENTITY_DOC)
            self.assertEqual(caught.exception.code, "PG_IDENTITY_METADATA_MISMATCH")
            inconsistent = json.loads(json.dumps(IDENTITY_DOC))
            inconsistent["has_mst2_physical_identity_binding"] = False
            with self.assertRaises(br.BackupError) as caught:
                br.verify_archive_identity(inconsistent, IDENTITY_DOC)
            self.assertEqual(caught.exception.code, "PG_IDENTITY_METADATA_MISMATCH")
            target = json.loads(json.dumps(IDENTITY_DOC))
            target["databases"]["project"]["oid"] = 16999
            target["system_identifier"] = "7300000000000000888"
            self.assertTrue(br.verify_archive_identity(document, IDENTITY_DOC))
            self.assertNotEqual(target["databases"]["project"]["oid"], document["databases"]["project"]["oid"])

    def test_dl106_missing_or_ambiguous_archive_identity_refuses(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = raw_archive(
                Path(tmp) / "missing.tar.gz",
                [{"name": "runtime/var-lib-mega2/data.bin", "data": b"payload-bytes"}],
            )
            with self.assertRaises(br.BackupError) as caught:
                br.read_archive_identity(missing)
            self.assertEqual(caught.exception.code, "PG_IDENTITY_MISSING")
            nested = identity_archive(
                Path(tmp) / "nested.tar.gz",
                extra=[{"name": "runtime/pg-physical-identity.json", "data": b"{}", "mode": 0o600}],
            )
            with self.assertRaises(br.BackupError) as caught:
                br.read_archive_identity(nested)
            self.assertEqual(caught.exception.code, "PG_IDENTITY_AMBIGUOUS")
            broken = identity_archive(Path(tmp) / "broken.tar.gz")
            bad = raw_archive(
                Path(tmp) / "list.tar.gz",
                [{"name": br.PG_IDENTITY_ARCHIVE_MEMBER, "data": b"[1]", "mode": 0o600}],
            )
            with self.assertRaises(br.BackupError) as caught:
                br.read_archive_identity(bad)
            self.assertEqual(caught.exception.code, "PG_IDENTITY_SCHEMA")
            self.assertTrue(broken.is_file())

    def test_dl106_target_without_the_rebind_primitive_refuses(self):
        runner = FakeRunner(help_text="Usage: mega2 service rebind-storage-identity --help\n")
        with self.assertRaises(br.BackupError) as caught:
            br.restore_identity_rebind(
                runner, IDENTITY_DOC, {"server_address": "127.0.0.1", "server_port": 15432},
                target_server_address="127.0.0.1", target_server_port=15432, image=IMAGE,
            )
        self.assertEqual(caught.exception.code, "MEGA2_IDENTITY_REBIND_UNSUPPORTED")
        self.assertEqual(runner.calls[0][:6], ["run", "--rm", "--network", "none", "--entrypoint", "mega2"])
        self.assertIn(IMAGE, runner.calls[0])
        self.assertIn("rebind-storage-identity", runner.calls[0])
        with self.assertRaises(br.BackupError) as missing_image:
            br.restore_identity_rebind(
                FakeRunner(), IDENTITY_DOC, {"server_address": "127.0.0.1", "server_port": 15432},
                target_server_address="127.0.0.1", target_server_port=15432,
            )
        self.assertEqual(missing_image.exception.code, "MEGA2_IDENTITY_REBIND_UNSUPPORTED")

    def test_dl106_rebind_runs_before_verify_clone_by_target_address(self):
        runner = FakeRunner()
        with HostFd(3, DSN) as host:
            result = br.restore_identity_rebind(
                runner, IDENTITY_DOC,
                {"server_address": "127.0.0.1", "server_port": 15432, "database_url_fd": 3},
                target_server_address="127.0.0.1", target_server_port=15432, image=IMAGE,
            )
            host.rewind()
        self.assertTrue(result["required"])
        self.assertEqual(result["phase"], "clone")
        self.assertEqual(result["target_server_address"], "127.0.0.1")
        self.assertEqual(result["target_server_port"], 15432)
        argv = result["argv"]
        self.assertEqual(argv[0:6], ["run", "--rm", "-i", "--network", "host", "--entrypoint"])
        self.assertNotIn("none", argv[:6])
        self.assertEqual(argv[argv.index("--database-url-fd") + 1], "0")
        self.assertIn("--target-server-address", argv)
        self.assertIn("--target-server-port", argv)
        self.assertIn("--expected-identity-json", argv)
        self.assertIn("--mode", argv)
        self.assertNotIn("gc06_stub", json.dumps(result))
        self.assertTrue(result["probe"]["advertises_rebind"])
        self.assertEqual(runner.inputs[-1], DSN)
        self.assertNotIn(DSN.decode("utf-8").strip(), " ".join(argv))
        unbound = br.restore_identity_rebind(
            runner, IDENTITY_WITHOUT_BINDING, {},
            target_server_address="127.0.0.1", target_server_port=15432, image=IMAGE,
        )
        self.assertFalse(unbound["required"])
        self.assertFalse(unbound["rebound"])
        mismatch = FakeRunner(rebind_rc=22, rebind_out="")
        with HostFd(3, DSN):
            with self.assertRaises(br.BackupError) as caught:
                br.restore_identity_rebind(
                    mismatch, IDENTITY_DOC, {},
                    target_server_address="127.0.0.1", target_server_port=15432, image=IMAGE,
                )
        self.assertEqual(caught.exception.code, "PG_IDENTITY_METADATA_MISMATCH")

    def test_dl106_sql_catalog_oracle_confirms_the_persisted_rebind(self):
        pg = FakePg(answers=oracle_answers())
        oracle = br.verify_identity_rebind_persisted(pg, "project", expected=expected_oracle())
        self.assertTrue(oracle["present"])
        self.assertEqual(oracle["database"], "project")
        self.assertEqual(oracle["database_oid"], 16391)
        self.assertIn("mst2_route_scope_valid", oracle["functiondef"])
        queried = [params for sql, params in pg.queries if "pg_database" in sql]
        self.assertEqual(queried, [("project",)])
        family_sql = [sql for sql, params in pg.queries if "mst2_metadata_family_identity" in sql and "to_regclass" not in sql]
        self.assertTrue(family_sql)
        self.assertIn("core_schema_oid", family_sql[0])
        self.assertIn("metadata_schema_oid", family_sql[0])
        self.assertNotIn("database_oid", family_sql[0])
        stale = FakePg(answers=oracle_answers(present=False))
        with self.assertRaises(br.BackupError) as caught:
            br.verify_identity_rebind_persisted(stale, "project", expected=expected_oracle())
        self.assertEqual(caught.exception.code, "SQL_CATALOG_ORACLE_MISMATCH")
        perturbed = FakePg(answers=oracle_answers(database_oid=16999, embedded=16999))
        with self.assertRaises(br.BackupError) as caught:
            br.verify_identity_rebind_persisted(perturbed, "project", expected=expected_oracle())
        self.assertEqual(caught.exception.code, "SQL_CATALOG_ORACLE_MISMATCH")
        other = FakePg(answers=oracle_answers(database="project"))
        with self.assertRaises(br.BackupError) as caught:
            br.verify_identity_rebind_persisted(other, "other", expected=expected_oracle())
        self.assertEqual(caught.exception.code, "SQL_CATALOG_ORACLE_MISMATCH")

    def test_dl106_restore_path_never_edits_the_metadata_catalogue_by_sql(self):
        allowed = [
            "REVOKE CONNECT ON DATABASE project FROM PUBLIC",
            "GRANT CONNECT ON DATABASE project TO PUBLIC",
            "SELECT oid FROM pg_database WHERE datname = %s",
        ]
        self.assertEqual(br.restore_sql_statements_guard(allowed), 3)
        for statement in (
            "UPDATE mst2_metadata_namespace SET oid = 1",
            "INSERT INTO mst2_metadata_family_identity VALUES (1)",
            "ALTER TABLE storage_route_metadata_family DISABLE TRIGGER ALL",
            "DROP TRIGGER mst2_metadata_family_identity_binding ON storage_route_metadata_family",
            "DROP TABLE storage_route_metadata_family",
            "CREATE OR REPLACE FUNCTION mst2_route_scope_valid() RETURNS boolean AS $$ SELECT 1 $$",
            "ALTER FUNCTION mst2_route_scope_valid(text) RENAME TO x",
            "MERGE INTO mst2_metadata_namespace USING x ON true",
            "COPY mst2_metadata_namespace FROM STDIN",
            "UPDATE\nmst2_metadata_namespace SET oid = 1",
            "DELETE  FROM mst2_metadata_namespace",
            "SELECT setval('mst2_metadata_namespace_oid_seq', 1)",
        ):
            with self.assertRaises(br.BackupError) as caught:
                br.restore_sql_statements_guard([statement])
            self.assertEqual(caught.exception.code, "IDENTITY_SQL_BYPASS_FORBIDDEN")

    def test_dl106_rebind_and_readback_happen_before_clone_startup(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = identity_archive(Path(tmp) / "restore.tar.gz")
            payload = Path(tmp) / "promotable" / "var-lib-mega2"
            payload.mkdir(parents=True)
            (payload / "marker.bin").write_bytes(b"promotable-bytes")
            events = []
            docker = FakeDocker(
                containers={"mega2": container_doc("mega2"), "rustfs": container_doc("rustfs", image_id="sha256:2222222222222222222222222222222222222222222222222222222222222222")},
                images={IMAGE, "sha256:2222222222222222222222222222222222222222222222222222222222222222"},
                events=events,
            )
            runner = FakeRunner(events=events)
            pg = FakePg(answers=oracle_answers())
            starts = []

            def start_target():
                starts.append(len(starts) + 1)
                events.append("start-%d" % starts[-1])

            with HostFd(3, DSN) as host:
                def rewind_start():
                    host.rewind()
                    start_target()

                report = br.prepare_restore_before_clone(
                    runner, pg, docker,
                    archive_path=archive,
                    source_identity=IDENTITY_DOC,
                    image=IMAGE,
                    target={"server_address": "127.0.0.1", "server_port": 15432, "database_url_fd": 3},
                    database="project",
                    expected_oracle=expected_oracle(),
                    start_target=rewind_start,
                    clone_kwargs=clone_kwargs(tmp),
                )
            self.assertTrue(report["rebind"]["rebound"])
            self.assertTrue(report["oracle_first"]["present"])
            self.assertTrue(report["oracle_second"]["present"])
            self.assertEqual(starts, [1, 2])
            self.assertTrue(report["clone"]["ready"])
            self.assertLess(events.index("rebind"), events.index("start-1"))
            self.assertLess(events.index("start-2"), events.index("clone-up"))
            self.assertTrue(any("--help" in call for call in runner.calls))
            self.assertEqual(runner.inputs[-1], DSN)

            blocked = FakeDocker(containers={"mega2": container_doc("mega2")}, images={IMAGE})
            with self.assertRaises(br.BackupError) as caught:
                br.prepare_restore_before_clone(
                    FakeRunner(help_text="no primitive"), pg, blocked,
                    archive_path=archive,
                    source_identity=IDENTITY_DOC,
                    image=IMAGE,
                    target={"server_address": "127.0.0.1", "server_port": 15432},
                    database="project",
                    expected_oracle=expected_oracle(),
                    clone_kwargs={"work_root": tmp, "images": {"mega2": IMAGE}, "promotable_root": Path(tmp) / "promotable"},
                )
            self.assertEqual(caught.exception.code, "MEGA2_IDENTITY_REBIND_UNSUPPORTED")
            self.assertFalse([call for call in blocked.calls if call[0] == "compose"])

    def test_dl106_rollback_restores_each_restart_policy_and_retry_limit(self):
        fence = br.restore_fence_document(
            "tx-policy",
            [
                container_doc("mega2", policy="unless-stopped"),
                container_doc("rustfs", policy="on-failure", running=False, retry=5),
            ],
            LOCK,
            expected_services=["mega2", "rustfs", "megaui-next"],
        )
        self.assertEqual(fence["restart_retry_limits"]["rustfs"], 5)
        docker = FakeDocker(containers={
            "mega2": container_doc("mega2", policy="no", running=False),
            "rustfs": container_doc("rustfs", policy="no", running=False),
        })
        report = br.rollback_restore_runtime(docker, fence)
        self.assertEqual(report["restart_policies"], {"mega2": "unless-stopped", "rustfs": "on-failure"})
        self.assertEqual(report["max_retry_counts"]["rustfs"], 5)
        self.assertIn(["update", "--restart=on-failure:5", "rustfs"], docker.calls)
        self.assertEqual(docker.containers["rustfs"]["HostConfig"]["RestartPolicy"]["MaximumRetryCount"], 5)
        self.assertEqual(report["subset_failures"], 0)
        updates = [i for i, call in enumerate(docker.calls) if call[0] == "update"]
        starts = [i for i, call in enumerate(docker.calls) if call[0] == "start"]
        self.assertTrue(updates)
        self.assertTrue(starts)
        self.assertLess(max(updates), min(starts))

    def test_dl106_rollback_starts_only_the_was_running_subset(self):
        fence = br.restore_fence_document(
            "tx-subset",
            [
                container_doc("mega2", running=True),
                container_doc("rustfs", running=False),
                container_doc("megaui-next", running=True),
            ],
            LOCK,
            expected_services=["mega2", "rustfs", "megaui-next", "website-next"],
        )
        docker = FakeDocker(containers={
            "mega2": container_doc("mega2", running=False),
            "rustfs": container_doc("rustfs", running=True),
            "megaui-next": container_doc("megaui-next", running=False),
        })
        report = br.rollback_restore_runtime(docker, fence)
        self.assertEqual(sorted(report["started"]), ["mega2", "megaui-next"])
        self.assertEqual(report["left_stopped"], ["rustfs"])
        self.assertEqual(report["created"], [])
        self.assertEqual(report["absent"], ["website-next"])
        self.assertFalse(docker.containers["rustfs"]["State"]["Running"])
        self.assertTrue(docker.containers["mega2"]["State"]["Running"])
        self.assertNotIn("website-next", docker.containers)
        self.assertIn(["stop", "rustfs"], docker.calls)
        was_running_unstarted = [
            name for name in ("mega2", "rustfs", "megaui-next")
            if fence["services"][name]["running"] and not docker.containers[name]["State"]["Running"]
        ]
        stopped_started = [
            name for name in ("mega2", "rustfs", "megaui-next")
            if not fence["services"][name]["running"] and docker.containers[name]["State"]["Running"]
        ]
        created = [name for name in report["absent"] if name in docker.containers]
        self.assertEqual(len(was_running_unstarted) + len(stopped_started) + len(created), 0)

    def test_dl106_rebuild_stops_a_service_that_was_not_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = FakeDocker(
                containers={
                    "mega2": container_doc("mega2", running=True),
                    "rustfs": container_doc("rustfs", running=False),
                },
                images={IMAGE},
            )
            fence = br.restore_fence_document(
                "tx-rebuild",
                [
                    container_doc("mega2", running=True),
                    container_doc("rustfs", running=False),
                ],
                LOCK,
            )
            br.tag_restore_containers(docker, fence, "tx-rebuild")
            br.write_restore_rollback_compose(tmp, fence, "tx-rebuild")
            br.open_restore_fence_state(tmp, fence)
            report = br.rebuild_restore_containers(docker, tmp, fence, "tx-rebuild")
            self.assertEqual(report["rebuilt"], ["mega2", "rustfs"])
            self.assertFalse(docker.containers["rustfs"]["State"]["Running"])
            self.assertTrue(docker.containers["mega2"]["State"]["Running"])
            self.assertEqual(report["subset_failures"], 0)
            self.assertIn("rustfs", report["left_stopped"])
            compose_ups = [call for call in docker.calls if call[0] == "compose" and "up" in call]
            self.assertTrue(compose_ups)
            self.assertTrue(all("--no-start" in call for call in compose_ups))
            self.assertTrue(all("-d" not in call for call in compose_ups))
            self.assertEqual(report["started"], ["mega2"])

    def test_dl106_probe_requires_immutable_image_and_exact_help_tokens(self):
        for image, help_text in (
            ("mega2:latest", REBIND_HELP),
            (IMAGE, REBIND_HELP.replace("--mode ", "--mode-extra ")),
        ):
            with self.subTest(image=image, help_text=help_text):
                runner = FakeRunner(help_text=help_text)
                with self.assertRaises(br.BackupError) as caught:
                    br.restore_identity_rebind(
                        runner, IDENTITY_DOC, {},
                        target_server_address="127.0.0.1", target_server_port=15432, image=image,
                    )
                self.assertEqual(caught.exception.code, "MEGA2_IDENTITY_REBIND_UNSUPPORTED")
                mutations = [call for call in runner.calls if "--help" not in call]
                self.assertEqual(mutations, [])
        with HostFd(3, DSN):
            with self.assertRaises(br.BackupError) as precondition:
                br.restore_identity_rebind(
                    FakeRunner(rebind_rc=23, rebind_out=""), IDENTITY_DOC, {},
                    target_server_address="127.0.0.1", target_server_port=15432, image=IMAGE,
                )
        self.assertEqual(precondition.exception.code, "REBIND_PRECONDITION_FAILED")

    def test_dl106_oracle_requires_exact_persisted_binding_rows(self):
        for answers in (
            oracle_answers(embedded=122001),
            oracle_answers(server_address="10.9.9.9/32"),
            oracle_answers(server_port=1),
        ):
            with self.subTest(answers=answers):
                with self.assertRaises(br.BackupError) as caught:
                    br.verify_identity_rebind_persisted(FakePg(answers=answers), "project", expected=expected_oracle())
                self.assertEqual(caught.exception.code, "SQL_CATALOG_ORACLE_MISMATCH")
        with self.assertRaises(br.BackupError) as empty_expected:
            br.verify_identity_rebind_persisted(FakePg(answers=oracle_answers()), "project", expected={})
        self.assertEqual(empty_expected.exception.code, "SQL_CATALOG_ORACLE_MISMATCH")

    def test_dl106_sql_guard_rejects_statement_smuggling(self):
        for statement in (
            "SELECT 1;UPDATE mst2_metadata_namespace SET database_oid=1",
            "SELECT 1;DROP TRIGGER x ON y",
            "GRANT CONNECT ON DATABASE p TO PUBLIC;UPDATE mst2_metadata_namespace SET server_port=1",
            "SELECT * INTO mst2_metadata_family_identity FROM x",
            "SELECT 1 /* comment */",
        ):
            with self.subTest(statement=statement):
                pg = FakePg()
                with self.assertRaises(br.BackupError) as caught:
                    br.restore_sql_query(pg, statement, ())
                self.assertEqual(caught.exception.code, "IDENTITY_SQL_BYPASS_FORBIDDEN")
                self.assertEqual(pg.queries, [])

    def test_dl106_every_bound_database_is_compared_and_read_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            multi = json.loads(json.dumps(IDENTITY_DOC))
            other = json.loads(json.dumps(multi["databases"]["project"]))
            other["datname"] = "other"
            other["oid"] = 16392
            multi["databases"]["other"] = other
            archive = identity_archive(Path(tmp) / "multi.tar.gz", document=multi)
            with self.assertRaises(br.BackupError) as missing:
                br.verify_archive_identity(br.read_archive_identity(archive), IDENTITY_DOC)
            self.assertEqual(missing.exception.code, "PG_IDENTITY_METADATA_MISMATCH")
            runner = FakeRunner()
            clients = {}

            def pg_factory(name):
                oid = 16391 if name == "project" else 16392
                client = FakePg(answers=oracle_answers(database=name, database_oid=oid), database=name)
                clients.setdefault(name, []).append(client)
                return client

            starts = []
            with HostFd(3, DSN) as host:
                def start_target():
                    host.rewind()
                    starts.append(len(starts) + 1)

                with mock.patch.object(br, "verify_clone", return_value={"ready": True}) as clone:
                    report = br.prepare_restore_before_clone(
                        runner, None, FakeDocker(),
                        archive_path=archive,
                        source_identity=multi,
                        image=IMAGE,
                        target={"server_address": "127.0.0.1", "server_port": 15432, "database_url_fd": 3},
                        database="project",
                        expected_oracle={
                            "project": expected_oracle(database_oid=16391),
                            "other": expected_oracle(database_oid=16392),
                        },
                        start_target=start_target,
                        clone_kwargs={},
                        pg_factory=pg_factory,
                    )
            self.assertEqual(starts, [1, 2])
            self.assertEqual(set(report["oracle_first_by_database"]), {"project", "other"})
            self.assertEqual(set(report["oracle_second_by_database"]), {"project", "other"})
            self.assertEqual(report["oracle_first_by_database"]["project"]["database_oid"], 16391)
            self.assertEqual(report["oracle_first_by_database"]["other"]["database_oid"], 16392)
            self.assertEqual(clone.call_count, 1)
            self.assertEqual(len(clients["project"]), 2)
            self.assertEqual(len(clients["other"]), 2)
            self.assertIsNot(clients["project"][0], clients["project"][1])

            missing_runner = FakeRunner()
            with mock.patch.object(br, "verify_clone") as blocked_clone:
                with self.assertRaises(br.BackupError):
                    br.prepare_restore_before_clone(
                        missing_runner, FakePg(answers=oracle_answers()), FakeDocker(),
                        archive_path=archive,
                        source_identity=IDENTITY_DOC,
                        image=IMAGE,
                        target={"server_address": "127.0.0.1", "server_port": 15432},
                        database="project",
                        expected_oracle=expected_oracle(),
                        start_target=lambda: None,
                        clone_kwargs={},
                    )
            self.assertEqual(missing_runner.calls, [])
            self.assertEqual(blocked_clone.call_count, 0)

    def test_dl106_double_start_and_stale_second_readback_block_clone(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = identity_archive(Path(tmp) / "double.tar.gz")
            kwargs = dict(
                archive_path=archive,
                source_identity=IDENTITY_DOC,
                image=IMAGE,
                target={"server_address": "127.0.0.1", "server_port": 15432, "database_url_fd": 3},
                database="project",
                expected_oracle=expected_oracle(),
                clone_kwargs={},
            )
            with mock.patch.object(br, "verify_clone") as clone:
                with self.assertRaises(br.BackupError) as missing_start:
                    br.prepare_restore_before_clone(FakeRunner(), FakePg(answers=oracle_answers()), FakeDocker(), **kwargs)
                self.assertEqual(missing_start.exception.code, "SQL_CATALOG_ORACLE_MISMATCH")
                self.assertEqual(clone.call_count, 0)

            starts = []

            def pg_factory(name):
                address = "10.9.9.9/32" if len(starts) == 2 else "127.0.0.1/32"
                return FakePg(answers=oracle_answers(database=name, server_address=address), database=name)

            with HostFd(3, DSN) as host:
                def start_target():
                    host.rewind()
                    starts.append(len(starts) + 1)

                with mock.patch.object(br, "verify_clone") as clone:
                    with self.assertRaises(br.BackupError) as stale:
                        br.prepare_restore_before_clone(
                            FakeRunner(), None, FakeDocker(), start_target=start_target, pg_factory=pg_factory, **kwargs
                        )
                    self.assertEqual(stale.exception.code, "SQL_CATALOG_ORACLE_MISMATCH")
                    self.assertEqual(starts, [1, 2])
                    self.assertEqual(clone.call_count, 0)

    def test_dl106_absence_requires_explicit_not_found_evidence(self):
        fence = br.restore_fence_document(
            "tx-inspect",
            [container_doc("mega2", running=True)],
            LOCK,
            expected_services=["mega2", "website-next"],
        )

        class DaemonFailureDocker(FakeDocker):
            def run(self, argv):
                if argv[0] == "inspect" and argv[-1] == "website-next":
                    return 1, "", "daemon unavailable"
                return super().run(argv)

        docker = DaemonFailureDocker(containers={"mega2": container_doc("mega2", running=False)})
        with self.assertRaises(br.BackupError) as caught:
            br.rollback_restore_runtime(docker, fence)
        self.assertEqual(caught.exception.code, "ROLLBACK_CONTAINER_MISSING")

    def test_dl106_public_cli_archive_stays_closed(self):
        deploy = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        for prefix in ([], ["--non-interactive"]):
            with self.subTest(prefix=prefix):
                proc = subprocess.run(
                    [str(deploy), *prefix, "restore", "--confirm-destroy"],
                    capture_output=True, text=True, timeout=30,
                )
                self.assertEqual(proc.returncode, 78)
                self.assertEqual(json.loads(proc.stderr)["error"]["code"], "RESTORE_NOT_YET_ENABLED")
                archive = subprocess.run(
                    [str(deploy), *prefix, "restore", "--confirm-destroy", "/nonexistent.tar.gz"],
                    capture_output=True, text=True, timeout=30,
                )
                self.assertNotEqual(archive.returncode, 0)
                self.assertNotIn("RESTORE_OK", archive.stdout + archive.stderr)

    def test_dl106_restore_cli_entry_stays_closed(self):
        err = io.StringIO()
        out = io.StringIO()
        self.assertFalse(br.RESTORE_CLI_OPEN)
        code = br.restore_cli(
            ["--non-interactive", "restore", "--confirm-destroy", "/nonexistent.tar.gz"], out=out, err=err
        )
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "RESTORE_NOT_YET_ENABLED")
        self.assertEqual(out.getvalue(), "")

    def test_dl106_selected_host_fd_is_forwarded_and_missing_input_refuses(self):
        runner = FakeRunner()
        with HostFd(3, DSN), HostFd(4, DSN_FD4):
            first = br.restore_identity_rebind(
                runner, IDENTITY_DOC, {"server_address": "127.0.0.1", "server_port": 15432, "database_url_fd": 3},
                target_server_address="127.0.0.1", target_server_port=15432, image=IMAGE, database_url_fd=3,
            )
            os.lseek(4, 0, os.SEEK_SET)
            second = br.restore_identity_rebind(
                FakeRunner(), IDENTITY_DOC, {"server_address": "127.0.0.1", "server_port": 15432, "database_url_fd": 4},
                target_server_address="127.0.0.1", target_server_port=15432, image=IMAGE, database_url_fd=4,
            )
        self.assertEqual(first["database_url_fd"], 3)
        self.assertEqual(second["database_url_fd"], 4)
        self.assertEqual(runner.inputs[-1], DSN)
        self.assertNotEqual(DSN, DSN_FD4)
        closed = FakeRunner()
        saved = None
        try:
            saved = os.dup(3)
        except OSError:
            saved = None
        try:
            try:
                os.close(3)
            except OSError:
                pass
            with self.assertRaises(br.BackupError) as caught:
                br.restore_identity_rebind(
                    closed, IDENTITY_DOC, {"server_address": "127.0.0.1", "server_port": 15432, "database_url_fd": 3},
                    target_server_address="127.0.0.1", target_server_port=15432, image=IMAGE,
                )
            self.assertEqual(caught.exception.code, "IDENTITY_REBIND_FAILED")
            self.assertFalse([call for call in closed.calls if "--help" not in call])
            self.assertNotIn("postgresql://", str(caught.exception))
        finally:
            if saved is not None:
                os.dup2(saved, 3)
                os.close(saved)

    def test_dl106_integer_identity_flag_is_rejected_before_probe(self):
        forged = json.loads(json.dumps(IDENTITY_DOC))
        forged["databases"]["project"]["has_mst2_physical_identity_binding"] = 1
        with tempfile.TemporaryDirectory() as tmp:
            archive = identity_archive(Path(tmp) / "typed.tar.gz", document=forged)
            runner = FakeRunner()
            with self.assertRaises(br.BackupError) as caught:
                br.prepare_restore_before_clone(
                    runner, FakePg(answers=oracle_answers()), FakeDocker(),
                    archive_path=archive,
                    source_identity=IDENTITY_DOC,
                    image=IMAGE,
                    target={"server_address": "127.0.0.1", "server_port": 15432, "database_url_fd": 3},
                    database="project",
                    expected_oracle=expected_oracle(),
                    start_target=lambda: None,
                    clone_kwargs={},
                )
            self.assertEqual(caught.exception.code, "PG_IDENTITY_METADATA_MISMATCH")
            self.assertEqual(runner.calls, [])

    def test_dl106_non_boolean_running_refuses_before_docker_mutation(self):
        fence = br.restore_fence_document(
            "tx-bool",
            [container_doc("mega2", running=False)],
            LOCK,
        )
        fence["services"]["mega2"]["running"] = "false"
        docker = FakeDocker(containers={"mega2": container_doc("mega2", running=False)})
        with self.assertRaises(br.BackupError) as caught:
            br.rollback_restore_runtime(docker, fence)
        self.assertEqual(caught.exception.code, "ROLLBACK_RUNTIME_MISMATCH")
        self.assertEqual(docker.calls, [])

    def test_dl106_oracle_binds_to_the_actual_target_and_skips_absent_family(self):
        pg = FakePg(answers=oracle_answers(family_present=False))
        oracle = br.verify_identity_rebind_persisted(
            pg, "project", expected=expected_oracle(family_required=False)
        )
        self.assertTrue(oracle["present"])
        self.assertIsNone(oracle["family"])
        family_reads = [sql for sql, params in pg.queries if "FROM mst2_metadata_family_identity" in sql]
        self.assertEqual(family_reads, [])
        with tempfile.TemporaryDirectory() as tmp:
            archive = identity_archive(Path(tmp) / "endpoint.tar.gz")
            with HostFd(3, DSN):
                with mock.patch.object(br, "verify_clone") as clone:
                    with self.assertRaises(br.BackupError) as caught:
                        br.prepare_restore_before_clone(
                            FakeRunner(), FakePg(answers=oracle_answers()), FakeDocker(),
                            archive_path=archive,
                            source_identity=IDENTITY_DOC,
                            image=IMAGE,
                            target={"server_address": "10.9.9.9", "server_port": 15432, "database_url_fd": 3},
                            database="project",
                            expected_oracle=expected_oracle(),
                            start_target=lambda: None,
                            clone_kwargs={},
                        )
                    self.assertEqual(caught.exception.code, "SQL_CATALOG_ORACLE_MISMATCH")
                    self.assertEqual(clone.call_count, 0)

    def test_dl106_stale_second_database_blocks_clone(self):
        with tempfile.TemporaryDirectory() as tmp:
            multi = json.loads(json.dumps(IDENTITY_DOC))
            other = json.loads(json.dumps(multi["databases"]["project"]))
            other["datname"] = "other"
            other["oid"] = 16392
            multi["databases"]["other"] = other
            archive = identity_archive(Path(tmp) / "stale-other.tar.gz", document=multi)
            starts = []

            def pg_factory(name):
                address = "127.0.0.1/32"
                if name == "other" and len(starts) == 2:
                    address = "10.9.9.9/32"
                oid = 16391 if name == "project" else 16392
                return FakePg(answers=oracle_answers(database=name, database_oid=oid, server_address=address), database=name)

            with HostFd(3, DSN) as host:
                def start_target():
                    host.rewind()
                    starts.append(len(starts) + 1)

                with mock.patch.object(br, "verify_clone") as clone:
                    with self.assertRaises(br.BackupError) as caught:
                        br.prepare_restore_before_clone(
                            FakeRunner(), None, FakeDocker(),
                            archive_path=archive,
                            source_identity=multi,
                            image=IMAGE,
                            target={"server_address": "127.0.0.1", "server_port": 15432, "database_url_fd": 3},
                            database="project",
                            expected_oracle={
                                "project": expected_oracle(database_oid=16391),
                                "other": expected_oracle(database_oid=16392),
                            },
                            start_target=start_target,
                            clone_kwargs={},
                            pg_factory=pg_factory,
                        )
                    self.assertEqual(caught.exception.code, "SQL_CATALOG_ORACLE_MISMATCH")
                    self.assertEqual(starts, [1, 2])
                    self.assertEqual(clone.call_count, 0)
