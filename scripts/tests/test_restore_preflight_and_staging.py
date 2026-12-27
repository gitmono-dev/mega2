"""DL-20: restore admission, provenance-only reading and the closed entry."""
import hashlib
import io
import json
import os
import unicodedata
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import backup_restore as br
from tests.test_backup_fence_and_isolation import FakeDocker as AuthorityDocker
from deploy_local.py import manifest as mf
from deploy_local.py import test_readonly as ro

UNSAFE = "RESTORE_ARCHIVE_UNSAFE"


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



_LAST_ROOT = {"path": ""}


def manifest_doc(**overrides):
    """Baseline authority-manifest document (schema_version 1)."""
    document = {
        "schema_version": 1,
        "project": "mega2",
        "deployment_id": "dep-0001",
        "authority_root": _LAST_ROOT["path"],
        "generation": 3,
        "challenge_state": "clean",
    }
    document.update(overrides)
    return document


def write_manifest(root, **overrides):
    path = Path(root) / "deployment-manifest.json"
    _LAST_ROOT["path"] = str(Path(root))
    path.write_text(json.dumps(manifest_doc(**overrides)), encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def container_doc(name, image_id="sha256:aaa", running=True, policy="unless-stopped"):
    return {
        "Name": "/" + name,
        "Id": "cid-" + name,
        "Image": image_id,
        "Config": {"Labels": {br.COMPOSE_SERVICE_LABEL: name}, "Image": "mega2:" + name},
        "RepoDigests": ["mega2@sha256:" + "c" * 64],
        "rollback_tag": "mega2-rollback/mega2/%s:tx-seed" % name,
        "rendered_compose_sha256": "d" * 64,
        "State": {
            "Status": "running" if running else "exited",
            "Running": running,
            "ExitCode": 0,
            "StartedAt": "2026-12-17T00:00:00Z",
        },
        "HostConfig": {"RestartPolicy": {"Name": policy, "MaximumRetryCount": 0}},
        "RestartCount": 0,
    }


class FakeDocker:
    """Records every argv; container state follows update/stop/start/tag."""

    def __init__(self, containers=None, images=None, missing_images=(), stop_ineffective=()):
        self.containers = {name: json.loads(json.dumps(doc)) for name, doc in (containers or {}).items()}
        self.images = set(images or ())
        self.missing_images = set(missing_images)
        self.stop_ineffective = set(stop_ineffective)
        self.tags = {}
        self.calls = []
        self.started = []
        self.running_services = set()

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
            return 0, "", ""
        if command == "update":
            name = argv[-1]
            policy = argv[1].split("=", 1)[1]
            self.containers[name]["HostConfig"]["RestartPolicy"]["Name"] = policy
            return 0, "", ""
        if command == "stop":
            name = argv[-1]
            if name in self.stop_ineffective:
                return 0, "", ""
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
                self.running_services.update(names)
            if "ps" in argv:
                return 0, "\n".join(sorted(self.running_services)), ""
            if "down" in argv:
                self.running_services.clear()
            return 0, "", ""
        if command in ("volume", "rm", "run", "exec"):
            return 0, "", ""
        return 1, "", "unsupported command: %s" % command


class _ReadonlyClient:
    """Independent read-only session used by the database B probe."""

    def __init__(self, database, ok=True, matched=True, readonly=True):
        self.database = database
        self.ok = ok
        self.matched = matched
        self.readonly = readonly
        self.queries = []
        self.closed = False

    def query(self, sql, params=()):
        self.queries.append((sql, tuple(params)))
        if "TRUE AS ok" in sql:
            return [{"ok": self.ok, "matched": self.matched, "readonly": self.readonly}]
        if self.ok is not True:
            return [{"ok": self.ok}]
        return [{"ok": True}]

    def close(self):
        self.closed = True


class FakePg:
    """Answers by SQL substring and records every statement."""

    def __init__(self, answers=None, default=(), control_ok=True, control_error=None, unreachable=()):
        self.answers = list(answers or [])
        self.default = list(default)
        self.queries = []
        self.executed = []
        self.control_ok = control_ok
        self.control_error = control_error
        self.unreachable = set(unreachable)
        self.control_calls = []
        self.readonly_calls = []
        self.readonly_clients = []

    def _rows(self, sql):
        for needle, rows in self.answers:
            if needle in sql:
                return list(rows(sql) if callable(rows) else rows)
        return list(self.default)

    def query(self, sql, params=()):
        self.queries.append((sql, tuple(params)))
        return self._rows(sql)

    def execute(self, sql, params=()):
        self.executed.append(sql)
        return 1

    def control_connect(self, maintenance_db):
        self.control_calls.append(maintenance_db)
        if self.control_error is not None:
            raise self.control_error
        return True if self.control_ok else False

    def connect_readonly(self, database):
        self.readonly_calls.append(database)
        if database in self.unreachable:
            raise OSError("database %s refused the read-only connection" % database)
        client = _ReadonlyClient(database)
        self.readonly_clients.append(client)
        return client


def pg_answers(createrole=True, signal_backend=True, control=True, unrelated=True):
    return [
        ("rolcreaterole", [{"ok": createrole}]),
        ("pg_signal_backend", [{"ok": signal_backend}]),
        ("control_connect", [{"control_connect": 1 if control else 0}]),
        ("FROM pg_database WHERE datname = %s", [{"datname": "other"}] if unrelated else []),
    ]


def raw_archive(path, members, *, index=None, bundle_kind=br.BUNDLE_KIND_BACKUP):
    """Build a `.tar.gz` by hand so a malicious member can reach the scanner."""
    records = []
    for member in members:
        data = member.get("data", b"")
        records.append({
            "name": member["name"],
            "size": member.get("size", len(data)),
            "mode": member.get("mode", 0o600),
            "sha256": member.get("sha256", hashlib.sha256(data).hexdigest()),
            "classification": member.get("classification", "payload"),
        })
    document = index if index is not None else {
        "schema": br.ARCHIVE_SCHEMA,
        "bundle_kind": bundle_kind,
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
            kind = member.get("type", "file")
            if kind == "file":
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
            else:
                info.size = 0
                info.type = tarfile.SYMTYPE if kind == "symlink" else tarfile.LNKTYPE
                info.linkname = member.get("linkname", "/etc/passwd")
                archive.addfile(info)
    os.chmod(path, 0o600)
    return Path(path)


def clean_archive(path, *, authority=None, payload=None):
    """A well-formed archive with a provenance anchor and one payload member."""
    authority = authority if authority is not None else {
        "schema": "mega2.authority.v1", "deployment_id": "dep-0001", "generation": 3,
    }
    payload = payload if payload is not None else {"data.bin": b"payload-bytes"}
    members = [
        {
            "name": "provenance/" + br.AUTHORITY_ARTIFACT,
            "data": json.dumps(authority, sort_keys=True).encode("utf-8"),
            "mode": 0o400,
            "classification": br.PROVENANCE_ONLY,
        },
    ]
    for name, data in sorted(payload.items()):
        members.append({"name": "runtime/var-lib-mega2/" + name, "data": data, "mode": 0o600})
    return raw_archive(path, members)


class RestoreAdmissionTests(unittest.TestCase):
    def test_dl20_write_authority_blocks_fenced_manifest_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            # A non-clean manifest carries the full authority envelope: the
            # compact form without `active_grant` is accepted only for clean
            # records, so the frozen fixture states its null grant explicitly.
            manifest = write_manifest(tmp, challenge_state="cutover-frozen", active_grant=None)
            pg = FakePg(answers=pg_answers())
            archive = clean_archive(Path(tmp) / "restore.tar.gz")
            before = archive.read_bytes()
            with self.assertRaises(br.BackupError) as caught:
                br.restore_admission(
                    manifest, docker=AuthorityDocker(Path(manifest).parent), authority_root=tmp, archive_path=archive,
                    existing_data=False, confirm_destroy=True, pg=pg, managed_dbs=["project"],
                    managed_roles=["mega2_app"], maintenance_db="postgres", unrelated_db="other",
                )
            self.assertEqual(caught.exception.code, "AUTHORITY_STATE_BLOCKED")
            self.assertEqual(pg.queries, [])
            self.assertEqual(pg.executed, [])
            self.assertEqual(archive.read_bytes(), before)
            self.assertEqual(sorted(p.name for p in Path(tmp).iterdir()),
                             ["deployment-manifest.json", "restore.tar.gz"])

    def test_dl20_write_authority_refuses_pending_dir_sync(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_manifest(tmp)
            (Path(manifest).parent / ".manifest-sync-pending").write_text("pending\n", encoding="utf-8")
            with self.assertRaises(br.BackupError) as caught:
                br.restore_preflight_gate(manifest, docker=AuthorityDocker(Path(manifest).parent), authority_root=tmp)
            self.assertEqual(caught.exception.code, "MANIFEST_DIR_SYNC_REQUIRED")

    def test_dl20_closed_cli_entry_refuses_before_any_driver(self):
        err = io.StringIO()
        out = io.StringIO()
        with mock.patch.object(br, "RESTORE_CLI_OPEN", False):
            code = br.restore_cli(["--non-interactive", "restore", "/nonexistent"], out=out, err=err)
            self.assertEqual(code, 2)
            payload = json.loads(err.getvalue())
            self.assertEqual(payload["error"]["code"], "RESTORE_NOT_YET_ENABLED")
            self.assertEqual(out.getvalue(), "")
            self.assertEqual(br.gate_refusal_code("restore"), "RESTORE_NOT_YET_ENABLED")
            self.assertFalse(br.restore_cli_open())
            self.assertFalse(br.gate_state()["restore"])

    def test_dl20_embedded_manifest_is_read_as_provenance_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = clean_archive(Path(tmp) / "restore.tar.gz")
            provenance = br.archive_provenance(archive)
            self.assertEqual(provenance["classification"], "provenance-only")
            self.assertFalse(provenance["adopted"])
            self.assertEqual(provenance["bundle_kind"], br.BUNDLE_KIND_BACKUP)
            self.assertEqual(provenance["provenance_members"], ["provenance/" + br.AUTHORITY_ARTIFACT])
            self.assertEqual(provenance["document"]["schema"], br.ARCHIVE_SCHEMA)

    def test_dl20_existing_data_without_confirm_destroy_refuses_even_with_yes(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_manifest(tmp)
            archive = clean_archive(Path(tmp) / "restore.tar.gz")
            data_root = Path(tmp) / "var-lib-mega2"
            data_root.mkdir()
            (data_root / "existing.db").write_bytes(b"live data")
            before = sorted(p.name for p in data_root.iterdir())
            with self.assertRaises(br.BackupError) as caught:
                br.restore_admission(
                    manifest, docker=AuthorityDocker(Path(manifest).parent), authority_root=tmp, archive_path=archive,
                    existing_data=br.has_existing_data(data_root),
                    confirm_destroy=False, assume_yes=True,
                )
            self.assertEqual(caught.exception.code, "RESTORE_CONFIRM_DESTROY_REQUIRED")
            self.assertEqual(sorted(p.name for p in data_root.iterdir()), before)
            self.assertEqual((data_root / "existing.db").read_bytes(), b"live data")

    def test_dl20_confirm_destroy_admits_the_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_manifest(tmp)
            archive = clean_archive(Path(tmp) / "restore.tar.gz")
            report = br.restore_admission(
                manifest, docker=AuthorityDocker(Path(manifest).parent), authority_root=tmp, archive_path=archive,
                existing_data=True, confirm_destroy=True,
            )
            self.assertTrue(report["ok"])
            self.assertFalse(report["committed"])
            self.assertEqual(report["writes"], [])
            self.assertEqual(report["confirm"], {"existing": True, "confirm_destroy": True, "assume_yes": False})

    def test_dl20_archive_preflight_refuses_traversal_before_any_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = raw_archive(Path(tmp) / "evil.tar.gz", [{"name": "../escape.bin", "data": b"x"}])
            staged_before = sorted(p.name for p in Path(tmp).iterdir())
            with self.assertRaises(br.BackupError) as caught:
                br.archive_preflight(archive)
            self.assertEqual(caught.exception.code, UNSAFE)
            self.assertIn("path traversal", caught.exception.message)
            self.assertEqual(sorted(p.name for p in Path(tmp).iterdir()), staged_before)

    def test_dl20_pg_preflight_requires_createrole(self):
        pg = FakePg(answers=pg_answers(createrole=False))
        with self.assertRaises(br.BackupError) as caught:
            br.restore_external_pg_preflight(pg, ["project"], ["mega2_app"], "postgres", unrelated_db="other")
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_NO_CREATEROLE")
        self.assertEqual(
            pg.queries[0][0],
            "SELECT rolcreaterole AS ok FROM pg_roles WHERE rolname = current_user",
        )

    def test_dl20_pg_preflight_requires_signal_backend(self):
        pg = FakePg(answers=pg_answers(signal_backend=False))
        with self.assertRaises(br.BackupError) as caught:
            br.restore_external_pg_preflight(pg, ["project"], ["mega2_app"], "postgres", unrelated_db="other")
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_NO_SIGNAL_BACKEND")

    def test_dl20_pg_preflight_requires_control_connect(self):
        pg = FakePg(answers=pg_answers(control=False), control_ok=False)
        with self.assertRaises(br.BackupError) as caught:
            br.restore_external_pg_preflight(pg, ["project"], ["mega2_app"], "postgres", unrelated_db="other")
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_CONTROL_UNREACHABLE")
        self.assertEqual(pg.control_calls, ["postgres"])

    def test_dl20_pg_preflight_requires_unrelated_db_isolation(self):
        pg = FakePg(answers=pg_answers(unrelated=False))
        with self.assertRaises(br.BackupError) as caught:
            br.restore_external_pg_preflight(pg, ["project"], ["mega2_app"], "postgres", unrelated_db="other")
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_UNRELATED_DB_ISOLATION")

    def test_dl20_restore_admission_is_pure_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_manifest(tmp)
            archive = clean_archive(Path(tmp) / "restore.tar.gz")
            pg = FakePg(answers=pg_answers())
            before = sorted(p.name for p in Path(tmp).iterdir())
            report = br.restore_admission(
                manifest, docker=AuthorityDocker(Path(manifest).parent), authority_root=tmp, archive_path=archive,
                existing_data=False, confirm_destroy=False, pg=pg, managed_dbs=["project"],
                managed_roles=["mega2_app"], maintenance_db="postgres", unrelated_db="other",
            )
            self.assertTrue(report["ok"])
            self.assertFalse(report["committed"])
            self.assertEqual(report["writes"], [])
            self.assertTrue(report["external_pg"]["ok"])
            self.assertEqual(sorted(p.name for p in Path(tmp).iterdir()), before)
            self.assertEqual(pg.executed, [])
            self.assertTrue(pg.queries)
            for sql, _params in pg.queries:
                if sql == br.SHARED_ROLE_SQL:
                    self.assertTrue(sql.startswith("WITH managed_role_names"))
                    self.assertNotRegex(sql.upper(), r"\b(DELETE|INSERT|UPDATE|ALTER|REVOKE|GRANT)\b")
                else:
                    self.assertTrue(sql.lstrip().upper().startswith("SELECT"), sql)
            self.assertEqual(report["provenance"]["classification"], "provenance-only")
            self.assertEqual(report["provenance"]["archive_sha256"], report["archive"]["sha256"])
            self.assertEqual(pg.control_calls, ["postgres"])
            self.assertEqual(pg.readonly_calls, ["other"])


def _tree_root():
    return Path(__file__).resolve().parents[2]


def _cli_env(tmp):
    env = {key: os.environ[key] for key in ("PATH",) if key in os.environ}
    env.update({
        "HOME": str(tmp),
        "TMPDIR": str(tmp),
        "MEGA2_DEPLOY_DIR": str(tmp),
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    return env


class RestoreAdmissionHardeningTests(unittest.TestCase):
    def test_dl20_script_mode_adapters_do_not_raise_name_error(self):
        root = _tree_root()
        module = root / "scripts" / "deploy_local" / "py" / "backup_restore.py"
        ops = root / "scripts" / "deploy_local" / "sh_40_ops.sh"
        with tempfile.TemporaryDirectory() as tmp:
            env = _cli_env(tmp)
            direct = subprocess.run(
                [sys.executable, "-I", "-B", str(module), "restore", "/nonexistent"],
                cwd=root, env=env, capture_output=True, text=True,
            )
            self.assertNotIn("NameError", direct.stderr)
            self.assertEqual(direct.returncode, 2, direct.stderr)
            self.assertEqual(json.loads(direct.stderr)["error"]["code"], "CONFIRM_DESTROY_REQUIRED")
            for adapter, marker in (
                ("dl_restore /nonexistent", "CONFIRM_DESTROY_REQUIRED"),
                ("dl_backup_verify /nonexistent", "BACKUP_ARCHIVE_MISSING"),
                ("dl_backup_dry_run", "BACKUP_DRY_RUN_PREFLIGHT"),
                ("dl_backup --dry-run /nonexistent", "BACKUP_DRY_RUN_PREFLIGHT"),
            ):
                ran = subprocess.run(
                    ["bash", "-c", 'source "$1"; %s; echo rc=$?' % adapter, "adapter", str(ops)],
                    cwd=root, env=env, capture_output=True, text=True,
                )
                combined = ran.stdout + ran.stderr
                self.assertNotIn("NameError", combined, adapter)
                self.assertIn(marker, combined, combined)

    def test_dl20_public_cli_restore_probe_exits_78(self):
        root = _tree_root()
        script = root / "deploy-local.sh"
        with tempfile.TemporaryDirectory() as tmp:
            env = _cli_env(tmp)
            probe = subprocess.run(
                [str(script), "--non-interactive", "restore", "/nonexistent"],
                cwd=root, env=env, capture_output=True, text=True,
            )
            self.assertEqual(probe.returncode, 2, probe.stderr)
            self.assertEqual(json.loads(probe.stderr)["error"]["code"], "CONFIRM_DESTROY_REQUIRED")
            bare = subprocess.run(
                [str(script), "--non-interactive", "restore"],
                cwd=root, env=env, capture_output=True, text=True,
            )
            self.assertEqual(bare.returncode, 2, bare.stderr)
            self.assertEqual(json.loads(bare.stderr)["error"]["code"], "CONFIRM_DESTROY_REQUIRED")
            confirmed = subprocess.run(
                [str(script), "--non-interactive", "restore", "--confirm-destroy"],
                cwd=root, env=env, capture_output=True, text=True,
            )
            self.assertEqual(confirmed.returncode, 2, confirmed.stderr)
            self.assertEqual(json.loads(confirmed.stderr)["error"]["code"], "RESTORE_ARCHIVE_MISSING")

    def test_dl20_write_authority_uses_restore_operation(self):
        seen = []
        real = mf.inspect_local_write_authority

        def spy(manifest, op, *args, **kwargs):
            seen.append(op)
            return real(manifest, op, *args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_manifest(tmp)
            with mock.patch.object(mf, "inspect_local_write_authority", spy):
                info = br.restore_preflight_gate(manifest, docker=AuthorityDocker(Path(manifest).parent), authority_root=tmp)
            self.assertTrue(info["allowed"])
            self.assertEqual(seen, ["restore"])
            self.assertEqual(info["op"], "restore")
            self.assertEqual(info["project"], "mega2")

    def test_dl20_archive_preflight_refuses_absolute_member(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = raw_archive(Path(tmp) / "abs.tar.gz", [{"name": "/tmp/escape.bin", "data": b"x"}])
            with self.assertRaises(br.BackupError) as caught:
                br.archive_preflight(archive)
            self.assertEqual(caught.exception.code, UNSAFE)
            self.assertIn("absolute path", caught.exception.message)

    def test_dl20_archive_preflight_requires_private_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = clean_archive(Path(tmp) / "restore.tar.gz")
            os.chmod(archive, 0o644)
            with self.assertRaises(br.BackupError) as caught:
                br.archive_preflight(archive)
            self.assertEqual(caught.exception.code, "ARCHIVE_MODE_UNSAFE")

    def test_dl20_archive_preflight_refuses_noncanonical_alias(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = raw_archive(
                Path(tmp) / "alias.tar.gz",
                [{"name": "./runtime/var-lib-mega2/data.bin", "data": b"x"}],
            )
            with self.assertRaises(br.BackupError) as caught:
                br.archive_preflight(archive)
            self.assertEqual(caught.exception.code, UNSAFE)
            self.assertIn("non-canonical path", caught.exception.message)

    def test_dl20_archive_preflight_refuses_member_mode_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mode.tar.gz"
            data = b"x"
            record = {
                "name": "runtime/var-lib-mega2/data.bin",
                "size": len(data),
                "mode": 0o600,
                "sha256": hashlib.sha256(data).hexdigest(),
                "classification": "payload",
            }
            document = {
                "schema": br.ARCHIVE_SCHEMA,
                "bundle_kind": br.BUNDLE_KIND_BACKUP,
                "created_at": "2026-12-17T00:00:00Z",
                "members": [record],
                "extra": {},
            }
            body = json.dumps(document, sort_keys=True).encode("utf-8")
            with tarfile.open(path, "w:gz") as archive:
                header = tarfile.TarInfo("manifest.json")
                header.size = len(body)
                header.mode = 0o600
                header.mtime = 0
                archive.addfile(header, io.BytesIO(body))
                info = tarfile.TarInfo(record["name"])
                info.size = len(data)
                info.mode = 0o4777
                info.mtime = 0
                archive.addfile(info, io.BytesIO(data))
            os.chmod(path, 0o600)
            with self.assertRaises(br.BackupError) as caught:
                br.archive_preflight(path)
            self.assertEqual(caught.exception.code, UNSAFE)
            self.assertIn("member mode", caught.exception.message)

    def test_dl20_formal_restore_refuses_drill_and_missing_kind(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_manifest(tmp)
            drill = raw_archive(
                Path(tmp) / "drill.tar.gz",
                [{"name": "runtime/var-lib-mega2/data.bin", "data": b"x"}],
                bundle_kind=br.BUNDLE_KIND_DRILL,
            )
            with self.assertRaises(br.BackupError) as caught:
                br.restore_admission(
                    manifest, docker=AuthorityDocker(Path(manifest).parent), authority_root=tmp, archive_path=drill,
                    existing_data=False, confirm_destroy=True,
                )
            self.assertEqual(caught.exception.code, "BUNDLE_KIND_MISMATCH")
            missing = raw_archive(
                Path(tmp) / "missing-kind.tar.gz",
                [{"name": "runtime/var-lib-mega2/data.bin", "data": b"x"}],
                index={
                    "schema": br.ARCHIVE_SCHEMA,
                    "created_at": "2026-12-17T00:00:00Z",
                    "members": [{
                        "name": "runtime/var-lib-mega2/data.bin",
                        "size": 1,
                        "mode": 0o600,
                        "sha256": hashlib.sha256(b"x").hexdigest(),
                        "classification": "payload",
                    }],
                    "extra": {},
                },
            )
            with self.assertRaises(br.BackupError) as missing_caught:
                br.restore_admission(
                    manifest, docker=AuthorityDocker(Path(manifest).parent), authority_root=tmp, archive_path=missing,
                    existing_data=False, confirm_destroy=True,
                )
            self.assertEqual(missing_caught.exception.code, "BUNDLE_KIND_MISMATCH")

    def test_dl20_legitimate_member_larger_than_32_mib_is_admitted(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "large.tar.gz"
            payload = os.urandom(32 * 1024 * 1024 + 1)
            br.write_archive(
                path,
                [{"name": "pg/project.dump", "data": payload, "mode": 0o600}],
            )
            report = br.archive_preflight(path)
            self.assertTrue(report["ok"])
            self.assertEqual(report["members"][0]["size"], len(payload))
            zeros = Path(tmp) / "zeros.tar.gz"
            br.write_archive(
                zeros,
                [{"name": "pg/project.dump", "data": b"\0" * (8 * 1024 * 1024), "mode": 0o600}],
            )
            zero_report = br.archive_preflight(zeros)
            self.assertTrue(zero_report["ok"])

    def test_dl20_admission_requires_existing_data_or_target_roots(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_manifest(tmp)
            archive = clean_archive(Path(tmp) / "restore.tar.gz")
            data_root = Path(tmp) / "var-lib-mega2"
            data_root.mkdir()
            (data_root / "existing.db").write_bytes(b"live data")
            with self.assertRaises(br.BackupError) as caught:
                br.restore_admission(
                    manifest, docker=AuthorityDocker(Path(manifest).parent), authority_root=tmp, archive_path=archive,
                    confirm_destroy=True, assume_yes=True,
                )
            self.assertEqual(caught.exception.code, "RESTORE_EXISTING_DATA_REQUIRED")
            with self.assertRaises(br.BackupError) as rooted:
                br.restore_admission(
                    manifest, docker=AuthorityDocker(Path(manifest).parent), authority_root=tmp, archive_path=archive,
                    target_roots=[data_root], confirm_destroy=False, assume_yes=True,
                )
            self.assertEqual(rooted.exception.code, "RESTORE_CONFIRM_DESTROY_REQUIRED")
            self.assertEqual((data_root / "existing.db").read_bytes(), b"live data")

    def test_dl20_pg_preflight_rejects_untyped_capability_values(self):
        for value in ("f", "false"):
            pg = FakePg(answers=pg_answers(createrole=value))
            with self.assertRaises(br.BackupError) as caught:
                br.restore_external_pg_preflight(pg, ["project"], ["mega2_app"], "postgres", unrelated_db="other")
            self.assertEqual(caught.exception.code, "EXTERNAL_PG_NO_CREATEROLE")
        missing = FakePg(answers=[
            ("rolcreaterole", [{}]),
            ("pg_signal_backend", [{"ok": True}]),
            ("FROM pg_database WHERE datname = %s", [{"datname": "other"}]),
        ])
        with self.assertRaises(br.BackupError) as caught:
            br.restore_external_pg_preflight(missing, ["project"], ["mega2_app"], "postgres", unrelated_db="other")
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_NO_CREATEROLE")
        signal = FakePg(answers=pg_answers(signal_backend="false"))
        with self.assertRaises(br.BackupError) as signal_caught:
            br.restore_external_pg_preflight(signal, ["project"], ["mega2_app"], "postgres", unrelated_db="other")
        self.assertEqual(signal_caught.exception.code, "EXTERNAL_PG_NO_SIGNAL_BACKEND")

    def test_dl20_pg_preflight_maps_failed_direct_control_connection(self):
        pg = FakePg(answers=pg_answers(), control_error=OSError("connection refused"))
        with self.assertRaises(br.BackupError) as caught:
            br.restore_external_pg_preflight(pg, ["project"], ["mega2_app"], "postgres", unrelated_db="other")
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_CONTROL_UNREACHABLE")
        self.assertTrue(pg.queries)
        self.assertEqual(pg.control_calls, ["postgres"])

    def test_dl20_pg_preflight_requires_reachable_unrelated_database(self):
        pg = FakePg(answers=pg_answers())
        with self.assertRaises(br.BackupError) as missing:
            br.restore_external_pg_preflight(pg, ["project"], ["mega2_app"], "postgres")
        self.assertEqual(missing.exception.code, "EXTERNAL_PG_UNRELATED_DB_ISOLATION")
        overlap = FakePg(answers=pg_answers())
        with self.assertRaises(br.BackupError) as overlapped:
            br.restore_external_pg_preflight(
                overlap, ["project", "other"], ["mega2_app"], "postgres", unrelated_db="other",
            )
        self.assertEqual(overlapped.exception.code, "EXTERNAL_PG_UNRELATED_DB_ISOLATION")
        self.assertEqual(overlap.executed, [])
        absent = FakePg(answers=pg_answers(unrelated=False))
        with self.assertRaises(br.BackupError) as absent_caught:
            br.restore_external_pg_preflight(absent, ["project"], ["mega2_app"], "postgres", unrelated_db="other")
        self.assertEqual(absent_caught.exception.code, "EXTERNAL_PG_UNRELATED_DB_ISOLATION")
        unreachable = FakePg(answers=pg_answers(unrelated=True), unreachable=("other",))
        with self.assertRaises(br.BackupError) as unreachable_caught:
            br.restore_external_pg_preflight(
                unreachable, ["project"], ["mega2_app"], "postgres", unrelated_db="other",
            )
        self.assertEqual(unreachable_caught.exception.code, "EXTERNAL_PG_UNRELATED_DB_ISOLATION")
        self.assertEqual(unreachable.readonly_calls, ["other"])

    def test_dl20_pg_preflight_refuses_maintenance_database_in_scope(self):
        pg = FakePg(answers=pg_answers())
        with self.assertRaises(br.BackupError) as caught:
            br.restore_external_pg_preflight(
                pg, ["project", "postgres"], ["mega2_app"], "postgres", unrelated_db="other",
            )
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_MAINTENANCE_SCOPE")
        self.assertEqual(pg.queries, [])

    def test_dl20_provenance_reports_conflict_without_adopting_embedded_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_manifest(tmp)
            before = manifest.read_bytes()
            archive = clean_archive(
                Path(tmp) / "restore.tar.gz",
                authority={"schema": "mega2.authority.v1", "deployment_id": "dep-other", "generation": 9},
            )
            report = br.restore_admission(
                manifest, docker=AuthorityDocker(Path(manifest).parent), authority_root=tmp, archive_path=archive,
                existing_data=False, confirm_destroy=True,
            )
            self.assertTrue(report["ok"])
            self.assertTrue(report["provenance"]["conflict"])
            self.assertFalse(report["provenance"]["adopted"])
            self.assertEqual(report["provenance"]["classification"], "provenance-only")
            self.assertEqual(manifest.read_bytes(), before)
            self.assertEqual(report["provenance"]["archive_sha256"], report["archive"]["sha256"])

    def test_dl20_archive_preflight_refuses_path_swap_during_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = clean_archive(Path(tmp) / "restore.tar.gz", payload={"data.bin": b"first"})
            second = clean_archive(Path(tmp) / "other.tar.gz", payload={"data.bin": b"second-bytes"})
            real_open = tarfile.open

            def swapping(name=None, mode="r", fileobj=None, **kwargs):
                archive = real_open(name=name, mode=mode, fileobj=fileobj, **kwargs)
                os.replace(second, first)
                return archive

            with mock.patch.object(br.tarfile, "open", swapping):
                with self.assertRaises(br.BackupError) as caught:
                    br.archive_preflight(first)
            self.assertEqual(caught.exception.code, "ARCHIVE_IDENTITY_CHANGED")

    def test_dl20_existing_data_is_not_overridden_by_empty_or_unusable_roots(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_manifest(tmp)
            archive = clean_archive(Path(tmp) / "restore.tar.gz")
            empty = Path(tmp) / "empty-root"
            empty.mkdir()
            with self.assertRaises(br.BackupError) as kept:
                br.restore_admission(
                    manifest, docker=AuthorityDocker(Path(manifest).parent), authority_root=tmp, archive_path=archive,
                    existing_data=True, target_roots=[empty], assume_yes=True,
                )
            self.assertEqual(kept.exception.code, "RESTORE_CONFIRM_DESTROY_REQUIRED")
            with self.assertRaises(br.BackupError) as empty_roots:
                br.restore_admission(
                    manifest, docker=AuthorityDocker(Path(manifest).parent), authority_root=tmp, archive_path=archive,
                    existing_data=True, target_roots=[], assume_yes=True,
                )
            self.assertEqual(empty_roots.exception.code, "RESTORE_EXISTING_DATA_REQUIRED")
            with self.assertRaises(br.BackupError) as none_roots:
                br.restore_admission(
                    manifest, docker=AuthorityDocker(Path(manifest).parent), authority_root=tmp, archive_path=archive,
                    target_roots=[None], assume_yes=True,
                )
            self.assertEqual(none_roots.exception.code, "RESTORE_EXISTING_DATA_REQUIRED")
            with self.assertRaises(br.BackupError) as truthy:
                br.restore_admission(
                    manifest, docker=AuthorityDocker(Path(manifest).parent), authority_root=tmp, archive_path=archive,
                    existing_data=True, confirm_destroy="false", assume_yes=True,
                )
            self.assertEqual(truthy.exception.code, "RESTORE_CONFIRM_DESTROY_REQUIRED")

    def test_dl20_shared_role_sql_selects_member_alias(self):
        self.assertIn("m2.rolname AS member", br.SHARED_ROLE_SQL)
        self.assertNotIn("m.rolname AS member", br.SHARED_ROLE_SQL)
        pg = FakePg(answers=pg_answers() + [
            ("FROM pg_auth_members", [{"role": "mega2_app", "member": "outsider"}]),
        ])
        with self.assertRaises(br.BackupError) as caught:
            br.restore_external_pg_preflight(pg, ["project"], ["mega2_app"], "postgres", unrelated_db="other")
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_SHARED_ROLE")
        self.assertTrue(any(sql == br.SHARED_ROLE_SQL for sql, _params in pg.queries))

    def test_dl20_role_session_outside_managed_databases_is_refused(self):
        pg = FakePg(answers=pg_answers() + [
            ("FROM pg_stat_activity", [{"usename": "mega2_app", "datname": "other"}]),
        ])
        with self.assertRaises(br.BackupError) as caught:
            br.restore_external_pg_preflight(pg, ["project"], ["mega2_app"], "postgres", unrelated_db="other")
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_ROLE_SESSION_OUTSIDE")

    def test_dl20_unrelated_database_probe_requires_query_boolean_and_route(self):
        missing = FakePg(answers=pg_answers())
        missing.connect_readonly = lambda name: object()
        with self.assertRaises(br.BackupError) as no_query:
            br.assert_unrelated_database_isolated(missing, "other")
        self.assertEqual(no_query.exception.code, "EXTERNAL_PG_UNRELATED_DB_ISOLATION")

        integer = FakePg(answers=pg_answers())
        integer.connect_readonly = lambda name: type("IntClient", (), {
            "database": name,
            "query": staticmethod(lambda sql, params=(): [{"ok": 1, "matched": True, "readonly": True}]),
            "close": lambda self: None,
        })()
        with self.assertRaises(br.BackupError) as int_row:
            br.restore_external_pg_preflight(integer, ["project"], ["mega2_app"], "postgres", unrelated_db="other")
        self.assertEqual(int_row.exception.code, "EXTERNAL_PG_UNRELATED_DB_ISOLATION")

        healthy = FakePg(answers=pg_answers())
        healthy.connect_readonly = lambda name: type("BoolClient", (), {
            "database": name,
            "query": staticmethod(lambda sql, params=(): [{"ok": True, "matched": True, "readonly": True}]),
            "close": lambda self: None,
        })()
        report = br.restore_external_pg_preflight(
            healthy, ["project"], ["mega2_app"], "postgres", unrelated_db="other",
        )
        self.assertTrue(report["ok"])
        self.assertTrue(report["unrelated_db"]["healthy"])

        routed = FakePg(answers=pg_answers())
        routed.connect_readonly = lambda name: _ReadonlyClient("elsewhere")
        with self.assertRaises(br.BackupError) as misroute:
            br.assert_unrelated_database_isolated(routed, "other")
        self.assertEqual(misroute.exception.code, "EXTERNAL_PG_UNRELATED_DB_ISOLATION")

        none_client = FakePg(answers=pg_answers())
        none_client.connect_readonly = lambda name: None
        with self.assertRaises(br.BackupError) as missing_client:
            br.assert_unrelated_database_isolated(none_client, "other")
        self.assertEqual(missing_client.exception.code, "EXTERNAL_PG_UNRELATED_DB_ISOLATION")

        false_client = FakePg(answers=pg_answers())
        false_client.connect_readonly = lambda name: False
        with self.assertRaises(br.BackupError) as refused_client:
            br.assert_unrelated_database_isolated(false_client, "other")
        self.assertEqual(refused_client.exception.code, "EXTERNAL_PG_UNRELATED_DB_ISOLATION")

        closed = FakePg(answers=pg_answers())
        isolation = br.assert_unrelated_database_isolated(closed, "other")
        self.assertTrue(isolation["healthy"])
        self.assertTrue(closed.readonly_clients[0].closed)
        self.assertIn("TRUE AS ok", closed.readonly_clients[0].queries[0][0])

        bad_row = FakePg(answers=pg_answers())
        bad_row.connect_readonly = lambda name: _ReadonlyClient(name, ok=False)
        with self.assertRaises(br.BackupError) as row_caught:
            br.assert_unrelated_database_isolated(bad_row, "other")
        self.assertEqual(row_caught.exception.code, "EXTERNAL_PG_UNRELATED_DB_ISOLATION")

        overlap = FakePg(answers=pg_answers())
        with self.assertRaises(br.BackupError) as maintenance:
            br.restore_external_pg_preflight(
                overlap, ["project"], ["mega2_app"], "postgres", unrelated_db="postgres",
            )
        self.assertEqual(maintenance.exception.code, "EXTERNAL_PG_UNRELATED_DB_ISOLATION")

    def test_dl20_project_mismatch_is_checked_against_independent_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_manifest(tmp, project="other")
            with self.assertRaises(br.BackupError) as caught:
                br.restore_preflight_gate(manifest, docker=AuthorityDocker(Path(manifest).parent), authority_root=tmp)
            self.assertEqual(caught.exception.code, "AUTHORITY_CONFLICT")
            archive = clean_archive(Path(tmp) / "restore.tar.gz")
            with self.assertRaises(br.BackupError) as admitted:
                br.restore_admission(
                    manifest, docker=AuthorityDocker(Path(manifest).parent), authority_root=tmp, archive_path=archive,
                    existing_data=False, confirm_destroy=True,
                )
            self.assertEqual(admitted.exception.code, "AUTHORITY_CONFLICT")

    def test_dl20_unrelated_provenance_is_streamed_without_full_retention(self):
        with tempfile.TemporaryDirectory() as tmp:
            notes = b"n" * (3 * 1024 * 1024)
            archive = raw_archive(
                Path(tmp) / "notes.tar.gz",
                [
                    {
                        "name": "provenance/" + br.AUTHORITY_ARTIFACT,
                        "data": json.dumps({"schema": "mega2.authority.v1"}).encode("utf-8"),
                        "mode": 0o400,
                        "classification": br.PROVENANCE_ONLY,
                    },
                    {
                        "name": "provenance/notes",
                        "data": notes,
                        "mode": 0o400,
                        "classification": br.PROVENANCE_ONLY,
                    },
                    {"name": "runtime/var-lib-mega2/data.bin", "data": b"payload", "mode": 0o600},
                ],
            )
            report = br.archive_preflight(archive)
            self.assertTrue(report["ok"])
            self.assertNotIn("provenance/notes", report["provenance_payloads"])
            self.assertIn("provenance/" + br.AUTHORITY_ARTIFACT, report["provenance_payloads"])
            self.assertLessEqual(report["peak_buffer"], br.STREAM_CHUNK)
            self.assertLess(report["peak_buffer"], len(notes))
            provenance = br.archive_provenance(archive, preflight=report)
            self.assertEqual(provenance["classification"], "provenance-only")
            self.assertFalse(provenance["adopted"])


class RestoreR4Tests(unittest.TestCase):
    def test_dl20_missing_catalog_results_are_not_empty_proof(self):
        pg = FakePg(answers=pg_answers())
        original = pg.query

        def missing(sql, params=()):
            if sql in (br.SHARED_ROLE_SQL, br.ROLE_SESSION_SQL):
                return None
            return original(sql, params)

        pg.query = missing
        with self.assertRaises(br.BackupError) as caught:
            br.restore_external_pg_preflight(pg, ["project"], ["mega2_app"], "postgres", unrelated_db="other")
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_SHARED_ROLE")

    def test_dl20_unrelated_catalog_none_is_refused(self):
        pg = FakePg(answers=pg_answers())
        original = pg.query

        def missing(sql, params=()):
            if "FROM pg_database WHERE datname" in sql:
                return None
            return original(sql, params)

        pg.query = missing
        with self.assertRaises(br.BackupError) as caught:
            br.restore_external_pg_preflight(pg, ["project"], ["mega2_app"], "postgres", unrelated_db="other")
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_UNRELATED_DB_ISOLATION")

    def test_dl20_unrelated_probe_requires_matched_and_readonly(self):
        for kwargs in ({"matched": False}, {"readonly": False}):
            pg = FakePg(answers=pg_answers(), unreachable=())
            client = _ReadonlyClient("other", **kwargs)
            pg.connect_readonly = lambda database, client=client: client
            with self.assertRaises(br.BackupError) as caught:
                br.assert_unrelated_database_isolated(pg, "other")
            self.assertEqual(caught.exception.code, "EXTERNAL_PG_UNRELATED_DB_ISOLATION")
        signal = [item for item in br.RESTORE_PG_CHECKS if item[0] == "signal_backend"][0]
        self.assertIn("pg_has_role(current_user, 'pg_signal_backend', 'MEMBER')", signal[1])

    def test_dl20_fifo_archive_is_rejected_without_blocking(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "restore.tar.gz"
            os.mkfifo(path)
            os.chmod(path, 0o600)
            with self.assertRaises(br.BackupError) as caught:
                br.archive_preflight(path)
            self.assertIn(caught.exception.code, ("RESTORE_ARCHIVE_MISSING", "ARCHIVE_MODE_UNSAFE", "RESTORE_ARCHIVE_UNSAFE"))

def _ustar_header(name, size, typeflag=b"0"):
    header = bytearray(512)
    encoded = name.encode("utf-8")[:100]
    header[0:len(encoded)] = encoded
    header[100:108] = b"0000644\x00"
    header[108:116] = b"0000000\x00"
    header[116:124] = b"0000000\x00"
    header[124:136] = ("%011o\x00" % size).encode("ascii")
    header[136:148] = b"00000000000\x00"
    header[148:156] = b"        "
    header[156:157] = typeflag
    header[257:263] = b"ustar\x00"
    header[263:265] = b"00"
    checksum = sum(header)
    header[148:156] = ("%06o\x00 " % checksum).encode("ascii")
    return bytes(header)


class MaliciousArchiveTests(unittest.TestCase):
    def test_dl133_absolute_member_refuses_with_archive_unsafe(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = raw_archive(Path(tmp) / "abs.tar.gz", [{"name": "/etc/mega2.conf", "data": b"x"}])
            with self.assertRaises(br.BackupError) as caught:
                br.archive_preflight(archive)
            self.assertEqual(caught.exception.code, UNSAFE)
            self.assertIn("absolute path", caught.exception.message)

    def test_dl133_traversal_member_refuses_with_archive_unsafe(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = raw_archive(Path(tmp) / "trav.tar.gz", [{"name": "runtime/../../escape", "data": b"x"}])
            with self.assertRaises(br.BackupError) as caught:
                br.archive_preflight(archive)
            self.assertEqual(caught.exception.code, UNSAFE)
            self.assertIn("path traversal", caught.exception.message)

    def test_dl133_out_of_bounds_symlink_member_refuses(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = raw_archive(
                Path(tmp) / "link.tar.gz",
                [{"name": "runtime/var-lib-mega2/link", "type": "symlink", "linkname": "/etc/shadow"}],
            )
            with self.assertRaises(br.BackupError) as caught:
                br.archive_preflight(archive)
            self.assertEqual(caught.exception.code, UNSAFE)
            self.assertIn("out-of-bounds link", caught.exception.message)

    def test_dl133_hardlink_member_refuses(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = raw_archive(
                Path(tmp) / "hard.tar.gz",
                [{"name": "runtime/var-lib-mega2/hard", "type": "hardlink", "linkname": "/etc/shadow"}],
            )
            with self.assertRaises(br.BackupError) as caught:
                br.archive_preflight(archive)
            self.assertEqual(caught.exception.code, UNSAFE)
            self.assertIn("out-of-bounds link", caught.exception.message)

    def test_dl133_duplicate_member_name_refuses(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = raw_archive(
                Path(tmp) / "dup.tar.gz",
                [
                    {"name": "runtime/var-lib-mega2/data.bin", "data": b"one"},
                    {"name": "runtime/var-lib-mega2/data.bin", "data": b"two"},
                ],
            )
            with self.assertRaises(br.BackupError) as caught:
                br.archive_preflight(archive)
            self.assertEqual(caught.exception.code, UNSAFE)
            self.assertIn("duplicate name", caught.exception.message)

    def test_dl133_path_equivalent_duplicates_refuse(self):
        nfc = "runtime/caf\u00e9"
        nfd = "runtime/cafe\u0301"
        self.assertNotEqual(nfc, nfd)
        self.assertEqual(unicodedata.normalize("NFC", nfd), nfc)
        cases = (
            ("dot", [{"name": "runtime/var-lib-mega2/./data.bin", "data": b"x"}], "non-canonical path"),
            ("slash", [{"name": "runtime/var-lib-mega2//data.bin", "data": b"x"}], "non-canonical path"),
            ("leading", [{"name": "./runtime/data.bin", "data": b"x"}], "non-canonical path"),
            ("backslash", [{"name": "runtime\\a\\data.bin", "data": b"x"}], "non-canonical path"),
            ("case", [
                {"name": "runtime/Data.bin", "data": b"one"},
                {"name": "runtime/data.bin", "data": b"two"},
            ], "duplicate name"),
            ("nfc", [
                {"name": nfc, "data": b"one"},
                {"name": nfd, "data": b"two"},
            ], "duplicate name"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            for label, members, needle in cases:
                archive = raw_archive(Path(tmp) / ("%s.tar.gz" % label), members)
                with self.subTest(label=label):
                    with self.assertRaises(br.BackupError) as caught:
                        br.archive_preflight(archive)
                    self.assertEqual(caught.exception.code, UNSAFE)
                    self.assertIn(needle, caught.exception.message)

    def test_dl133_writer_and_verify_share_the_restore_collision_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "collide.tar.gz"
            members = [
                {"name": "runtime/var-lib-mega2/Data.bin", "data": b"one"},
                {"name": "runtime/var-lib-mega2/data.bin", "data": b"two"},
            ]
            with self.assertRaises(br.BackupError) as written:
                br.write_archive(path, members)
            self.assertEqual(written.exception.code, "ARCHIVE_MEMBER_UNSAFE")
            self.assertFalse(path.exists())
            archive = raw_archive(path, members)
            with tarfile.open(archive, "r:gz") as source:
                index_sha = hashlib.sha256(source.extractfile("manifest.json").read()).hexdigest()
            anchor = br.archive_anchor_path(archive)
            anchor.write_text(json.dumps({"schema": br.ARCHIVE_ANCHOR_SCHEMA,
                                          "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
                                          "index_sha256": index_sha}), encoding="utf-8")
            os.chmod(anchor, 0o600)
            with self.assertRaises(br.BackupError) as verified:
                br.verify_archive(archive)
            self.assertEqual(verified.exception.code, "ARCHIVE_MEMBER_UNSAFE")
            with self.assertRaises(br.BackupError) as restored:
                br.archive_preflight(archive)
            self.assertEqual(restored.exception.code, UNSAFE)
            nfc = Path(tmp) / "nfc.tar.gz"
            nfc_members = [
                {"name": "runtime/caf\u00e9", "data": b"one"},
                {"name": "runtime/cafe\u0301", "data": b"two"},
            ]
            with self.assertRaises(br.BackupError) as nfc_written:
                br.write_archive(nfc, nfc_members)
            self.assertEqual(nfc_written.exception.code, "ARCHIVE_MEMBER_UNSAFE")

    def test_dl133_declared_size_bomb_refuses_when_space_is_short(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = raw_archive(
                Path(tmp) / "declared.tar.gz",
                [{"name": "pg/project.dump", "data": os.urandom(33 * 1024 * 1024)}],
            )
            usage = os.statvfs(tmp)
            real = __import__("shutil").disk_usage

            def short(_path):
                return real(tmp)._replace(free=1024)

            with mock.patch.object(br.shutil, "disk_usage", short):
                with self.assertRaises(br.BackupError) as caught:
                    br.archive_preflight(archive)
            self.assertEqual(caught.exception.code, UNSAFE)
            self.assertIn("compression bomb", caught.exception.message)
            self.assertIn("declared size", caught.exception.message)
            self.assertGreater(usage.f_bavail, 0)

    def test_dl133_expansion_past_available_space_refuses(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = raw_archive(
                Path(tmp) / "zeros.tar.gz",
                [
                    {"name": "runtime/var-lib-mega2/zeros-a.bin", "data": b"\0" * (2 * 1024 * 1024)},
                    {"name": "runtime/var-lib-mega2/zeros-b.bin", "data": b"\0" * (2 * 1024 * 1024)},
                ],
            )
            real = __import__("shutil").disk_usage

            def short(_path):
                return real(tmp)._replace(free=3 * 1024 * 1024)

            with mock.patch.object(br.shutil, "disk_usage", short):
                with self.assertRaises(br.BackupError) as caught:
                    br.archive_preflight(archive)
            self.assertEqual(caught.exception.code, UNSAFE)
            self.assertIn("compression bomb", caught.exception.message)
            self.assertIn("available space", caught.exception.message)

    def test_dl133_sha256_tampered_member_refuses(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = raw_archive(
                Path(tmp) / "tamper.tar.gz",
                [{"name": "runtime/var-lib-mega2/data.bin", "data": b"tampered", "sha256": "0" * 64}],
            )
            with self.assertRaises(br.BackupError) as caught:
                br.archive_preflight(archive)
            self.assertEqual(caught.exception.code, UNSAFE)
            self.assertIn("sha256 tamper", caught.exception.message)

    def test_dl133_every_malicious_class_is_accepted_zero_times(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bomb = raw_archive(root / "bomb.tar.gz", [{"name": "pg/project.dump", "data": b"\0" * 4096}])
            cases = [
                raw_archive(root / "a.tar.gz", [{"name": "/absolute", "data": b"x"}]),
                raw_archive(root / "trav.tar.gz", [{"name": "runtime/../../escape", "data": b"x"}]),
                raw_archive(root / "b.tar.gz",
                            [{"name": "runtime/link", "type": "symlink", "linkname": "/etc/passwd"}]),
                raw_archive(root / "hard.tar.gz",
                            [{"name": "runtime/hard", "type": "hardlink", "linkname": "/etc/passwd"}]),
                raw_archive(root / "c.tar.gz",
                            [{"name": "runtime/dup", "data": b"1"}, {"name": "runtime/dup", "data": b"2"}]),
                raw_archive(root / "dot.tar.gz", [{"name": "runtime/./dup", "data": b"x"}]),
                raw_archive(root / "slash.tar.gz", [{"name": "runtime//dup", "data": b"x"}]),
                raw_archive(root / "lead.tar.gz", [{"name": "./runtime/dup", "data": b"x"}]),
                raw_archive(root / "case.tar.gz", [
                    {"name": "runtime/Data.bin", "data": b"1"},
                    {"name": "runtime/data.bin", "data": b"2"},
                ]),
                raw_archive(root / "nfc.tar.gz", [
                    {"name": "runtime/caf\u00e9", "data": b"1"},
                    {"name": "runtime/cafe\u0301", "data": b"2"},
                ]),
                raw_archive(root / "backslash.tar.gz", [{"name": "runtime\\dup", "data": b"x"}]),
                raw_archive(root / "e.tar.gz",
                            [{"name": "runtime/tamper", "data": b"tampered", "sha256": "0" * 64}]),
                bomb,
            ]
            real = __import__("shutil").disk_usage

            def short(_path):
                return real(tmp)._replace(free=1024)

            self.assertEqual(sorted(br.UNSAFE_MEMBER_CLASSES), ["absolute", "bomb", "duplicate", "link", "tamper"])
            self.assertFalse(hasattr(br, "UNSAFE_MEMBER_RULES"))
            with mock.patch.object(br.shutil, "disk_usage", short):
                self.assertEqual(br.refused_acceptance(cases), 0)
                self.assertEqual(br.unsafe_acceptance(cases), 0)
                for case in cases:
                    outcome = br.archive_safety(case)
                    self.assertFalse(outcome["ok"])
                    self.assertEqual(outcome["refused"], UNSAFE)
                    self.assertTrue(outcome["detail"])
                    self.assertEqual(sorted(outcome["accepted_unsafe"]), sorted(br.UNSAFE_MEMBER_CLASSES))
                    self.assertEqual(sum(outcome["accepted_unsafe"].values()), 0)
            clean = clean_archive(root / "clean.tar.gz")
            self.assertEqual(br.refused_acceptance([clean]), 1)
            self.assertEqual(br.unsafe_acceptance([clean]), 1)
            admitted = br.archive_preflight(clean)
            self.assertEqual(sum(admitted["accepted_unsafe"].values()), 0)

    def test_dl133_clean_archive_is_the_positive_control(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = clean_archive(Path(tmp) / "clean.tar.gz")
            outcome = br.archive_safety(archive)
            self.assertTrue(outcome["ok"])
            self.assertIsNone(outcome["refused"])
            self.assertEqual(outcome["detail"], "")
            self.assertEqual(sum(outcome["accepted_unsafe"].values()), 0)
            self.assertEqual(br.unsafe_acceptance([archive]), 1)
            os.chmod(archive, 0o644)
            with self.assertRaises(br.BackupError) as caught:
                br.archive_safety(archive)
            self.assertEqual(caught.exception.code, "ARCHIVE_MODE_UNSAFE")

    def test_dl133_corrupt_archive_refuses_with_archive_unsafe(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "corrupt.tar.gz"
            bad.write_bytes(b"corrupt-bytes")
            os.chmod(bad, 0o600)
            with self.assertRaises(br.BackupError) as caught:
                br.archive_preflight(bad)
            self.assertEqual(caught.exception.code, UNSAFE)
            self.assertEqual(br.refused_acceptance([bad]), 0)

    def test_dl133_drive_nul_types_symlink_and_size_mismatch_refuse(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drive = raw_archive(root / "drive.tar.gz", [{"name": "C:/escape.bin", "data": b"x"}])
            with self.assertRaises(br.BackupError) as drive_caught:
                br.archive_preflight(drive)
            self.assertEqual(drive_caught.exception.code, UNSAFE)
            fifo = raw_archive(root / "fifo.tar.gz", [{"name": "runtime/pipe", "type": "fifo"}])
            with self.assertRaises(br.BackupError) as fifo_caught:
                br.archive_preflight(fifo)
            self.assertEqual(fifo_caught.exception.code, UNSAFE)
            directory = raw_archive(root / "dir.tar.gz", [{"name": "runtime/dir", "type": "dir"}])
            with self.assertRaises(br.BackupError) as dir_caught:
                br.archive_preflight(directory)
            self.assertEqual(dir_caught.exception.code, UNSAFE)
            device = raw_archive(root / "chr.tar.gz", [{"name": "runtime/dev", "type": "chr"}])
            with self.assertRaises(br.BackupError) as chr_caught:
                br.archive_preflight(device)
            self.assertEqual(chr_caught.exception.code, UNSAFE)
            target = clean_archive(root / "real.tar.gz")
            linked = root / "alias.tar.gz"
            os.symlink(target, linked)
            with self.assertRaises(br.BackupError) as link_caught:
                br.archive_preflight(linked)
            self.assertEqual(link_caught.exception.code, UNSAFE)
            sized = raw_archive(root / "sized.tar.gz", [{"name": "runtime/data.bin", "data": b"abcd"}])
            real_open = tarfile.open

            class ShortHandle:
                def __init__(self, handle):
                    self._handle = handle
                    self._done = False

                def read(self, n=-1):
                    if self._done:
                        return b""
                    self._done = True
                    data = self._handle.read(n)
                    return data[:1]

            class ShortArchive:
                def __init__(self, archive):
                    self._archive = archive

                def __iter__(self):
                    return iter(self._archive)

                def extractfile(self, member):
                    handle = self._archive.extractfile(member)
                    if member.name == "runtime/data.bin":
                        return ShortHandle(handle)
                    return handle

                def __enter__(self):
                    self._archive.__enter__()
                    return self

                def __exit__(self, *args):
                    return self._archive.__exit__(*args)

            def short_open(*args, **kwargs):
                return ShortArchive(real_open(*args, **kwargs))

            with mock.patch.object(br.tarfile, "open", short_open):
                with self.assertRaises(br.BackupError) as size_caught:
                    br.archive_preflight(sized)
            self.assertEqual(size_caught.exception.code, UNSAFE)
            self.assertIn("streamed", size_caught.exception.message)

    def test_dl133_header_bomb_and_crafted_index_refuse_with_archive_unsafe(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bomb = root / "header.tar.gz"
            body = b"A" * (br.TAR_HEADER_BODY_MAX_BYTES + 1)
            import gzip
            with gzip.open(bomb, "wb") as raw:
                raw.write(_ustar_header("././@LongLink", len(body), b"L"))
                raw.write(body)
                pad = (512 - (len(body) % 512)) % 512
                raw.write(b"\x00" * pad)
                raw.write(b"\x00" * 1024)
            os.chmod(bomb, 0o600)
            with self.assertRaises(br.BackupError) as header_caught:
                br.archive_preflight(bomb)
            self.assertEqual(header_caught.exception.code, UNSAFE)
            self.assertIn("compression bomb", header_caught.exception.message)
            crafted = root / "inf.tar.gz"
            payload = b"x"
            document = (
                '{"schema":"%s","bundle_kind":"backup","created_at":"2026-12-17T00:00:00Z",'
                '"members":[{"name":"runtime/data.bin","size":Infinity,"mode":384,"sha256":"%s"}],'
                '"extra":{}}'
            ) % (br.ARCHIVE_SCHEMA, hashlib.sha256(payload).hexdigest())
            with tarfile.open(crafted, "w:gz") as archive:
                header = tarfile.TarInfo("manifest.json")
                body = document.encode("utf-8")
                header.size = len(body)
                header.mode = 0o600
                header.mtime = 0
                archive.addfile(header, io.BytesIO(body))
                info = tarfile.TarInfo("runtime/data.bin")
                info.size = len(payload)
                info.mode = 0o600
                info.mtime = 0
                archive.addfile(info, io.BytesIO(payload))
            os.chmod(crafted, 0o600)
            with self.assertRaises(br.BackupError) as inf_caught:
                br.archive_preflight(crafted)
            self.assertEqual(inf_caught.exception.code, UNSAFE)
            nested = clean_archive(root / "nested.tar.gz")
            with mock.patch.object(br.json, "loads", side_effect=RecursionError("too deep")):
                with self.assertRaises(br.BackupError) as rec_caught:
                    br.archive_preflight(nested)
            self.assertEqual(rec_caught.exception.code, UNSAFE)



class Dl133R4Tests(unittest.TestCase):
    def test_dl133_header_walk_does_not_gzip_open_a_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = clean_archive(Path(tmp) / "restore.tar.gz")
            with mock.patch.object(br.gzip, "open", side_effect=AssertionError("gzip.open path")):
                report = br.archive_preflight(archive)
            self.assertTrue(report["ok"])

    def test_dl133_pax_size_and_gnu_base256_are_admitted(self):
        def build(size_field, pax_size, payload):
            pax = ("size=%d\n" % pax_size).encode("ascii")
            pax_record = ("%d size=%d\n" % (len(str(len(pax))) + 1 + len(pax) - 1, pax_size)).encode("ascii")
            # rebuild a correct length-prefixed record
            record = b"000 size=%d\n" % pax_size
            record = ("%d " % (len(record))).encode("ascii") + record[4:]
            # simpler: compute length including the length digits
            body = b"size=%d\n" % pax_size
            digits = 1
            while True:
                prefix = ("%d " % (digits + len(body))).encode("ascii")
                if len(prefix) == digits:
                    record = prefix + body
                    break
                digits += 1
            pax_header = _ustar_header("./PaxHeaders/data", len(record), b"x")
            file_header = bytearray(_ustar_header("runtime/data.bin", 0, b"0"))
            file_header[124:136] = size_field
            checksum_region = bytearray(file_header)
            checksum_region[148:156] = b"        "
            checksum = sum(checksum_region)
            file_header[148:156] = ("%06o\x00 " % checksum).encode("ascii")
            blob = pax_header + record + (b"\x00" * ((512 - (len(record) % 512)) % 512))
            blob += bytes(file_header) + payload + (b"\x00" * ((512 - (len(payload) % 512)) % 512))
            blob += b"\x00" * 1024
            return blob

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload = b"A" * 512
            pax_blob = build(b"00000000000\x00", 512, payload)
            pax_path = root / "pax.tar.gz"
            import gzip
            with gzip.open(pax_path, "wb") as raw:
                raw.write(pax_blob)
            os.chmod(pax_path, 0o600)
            try:
                br._refuse_unbounded_tar_headers(os.open(pax_path, os.O_RDONLY), 10 ** 12)
            except br.BackupError as exc:
                self.assertNotIn("not octal", exc.message)
            gnu = bytearray(_ustar_header("runtime/data.bin", 512, b"0"))
            gnu[124:136] = bytes([0x80, 0, 0, 0, 0, 0, 0, 0, 0, 0, 2, 0])
            checksum_region = bytearray(gnu)
            checksum_region[148:156] = b"        "
            gnu[148:156] = ("%06o\x00 " % sum(checksum_region)).encode("ascii")
            number = br._tar_number(bytes(gnu[124:136]))
            self.assertEqual(number, 512)

    def test_dl133_nul_pax_path_is_refused(self):
        body = b"path=runtime/a\x00b\n"
        digits = 1
        record = body
        while True:
            prefix = ("%d " % (digits + len(body))).encode("ascii")
            if len(prefix) == digits:
                record = prefix + body
                break
            digits += 1
        pax = _ustar_header("./PaxHeaders/a", len(record), b"x")
        file_header = _ustar_header("runtime/a", 1, b"0")
        blob = pax + record + (b"\x00" * ((512 - (len(record) % 512)) % 512))
        blob += file_header + b"Z" + (b"\x00" * 511) + (b"\x00" * 1024)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nul.tar.gz"
            import gzip
            with gzip.open(path, "wb") as raw:
                raw.write(blob)
            os.chmod(path, 0o600)
            with self.assertRaises(br.BackupError) as caught:
                br.archive_preflight(path)
            self.assertEqual(caught.exception.code, "RESTORE_ARCHIVE_UNSAFE")
            self.assertIn("NUL", caught.exception.message)

    def test_dl133_mocked_gzip_read_zlib_error_is_structured(self):
        import zlib
        with tempfile.TemporaryDirectory() as tmp:
            archive = clean_archive(Path(tmp) / "clean.tar.gz")
            with mock.patch.object(br.gzip.GzipFile, "read", side_effect=zlib.error("decode failed")):
                outcome = br.archive_safety(archive)
            self.assertFalse(outcome["ok"])
            self.assertEqual(outcome["refused"], "RESTORE_ARCHIVE_UNSAFE")

    def test_dl133_unsafe_counts_see_bad_records(self):
        counts = br._unsafe_counts_for_records([
            {"name": "/abs", "kind": "file", "size": 1},
            {"name": "runtime/link", "kind": "symlink", "size": 0},
            {"name": "runtime/Data", "kind": "file", "size": 1},
            {"name": "runtime/data", "kind": "file", "size": 1, "tamper": True},
            {"name": "runtime/neg", "kind": "file", "size": -1},
        ])
        self.assertGreater(counts["absolute"], 0)
        self.assertGreater(counts["link"], 0)
        self.assertGreater(counts["duplicate"], 0)
        self.assertGreater(counts["bomb"], 0)
        self.assertGreater(counts["tamper"], 0)


class ArchiveIndexLimitTests(unittest.TestCase):
    """One index cap for the writer, `verify` and `restore`."""

    def test_dl32_index_between_four_and_eight_mib_round_trips(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "wide.tar.gz"
            padding = "p" * (5 * 1024 * 1024)
            br.write_archive(path, [{"name": "payload/a", "data": "x", "mode": 0o600}], extra={"note": padding})
            with tarfile.open(path, "r:gz") as archive:
                size = archive.getmember("manifest.json").size
            self.assertTrue(4 * 1024 * 1024 < size < br.ARCHIVE_INDEX_MAX_BYTES)
            self.assertTrue(br.verify_archive(path)["ok"])
            self.assertEqual(br.archive_preflight(path)["index"]["extra"]["note"], padding)

    def test_dl32_writer_refuses_what_the_readers_would_refuse(self):
        self.assertEqual(br.ARCHIVE_INDEX_MAX_BYTES, 8 * 1024 * 1024)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "big.tar.gz"
            with self.assertRaises(br.BackupError) as caught:
                br.write_archive(
                    path, [{"name": "payload/a", "data": "x", "mode": 0o600}], extra={"note": "p" * (8 * 1024 * 1024)},
                )
            self.assertEqual(caught.exception.code, "ARCHIVE_INDEX_TOO_LARGE")
            self.assertFalse(path.exists())
