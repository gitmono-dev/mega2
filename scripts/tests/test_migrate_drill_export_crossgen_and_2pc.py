"""Wave 5D Part 2: DL-114 drill export identity, tail 2PC and cross-generation guard."""
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_SCRIPTS = Path(__file__).resolve().parents[1]
_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_SCRIPTS))
from deploy_local.py import backup_restore as br
from deploy_local.py import migrator as mg

SCRIPT = _ROOT / "deploy-local.sh"
PASSPHRASE = b"drill-pass"
MASTER_SALT = bytes(range(16))
ENC_SALT = bytes(range(8))
SALTED_PROBE = {"has_salted_header": False, "header": "", "salt": "0102030405060708"}
SYSTEM_ID = "7300000000000000001"


class IdentityPg:
    """Answers identity catalogs and the managed prepared-transaction count."""

    def __init__(self, managed_dbs=("mega2",), *, pending=0, oid=16391):
        self.managed_dbs = list(managed_dbs)
        self.pending = int(pending)
        self.oid = int(oid)
        self.queries = []

    def query(self, sql, params=()):
        self.queries.append((sql, tuple(params)))
        if "pg_control_system" in sql:
            return [{"system_identifier": SYSTEM_ID}]
        if "storage_route_metadata_family" in sql:
            database = params[0]
            return [{
                "datname": database,
                "oid": self.oid,
                "binding_triggers": 1,
                "metadata_namespaces": 1,
            }]
        if "pg_prepared_xacts" in sql:
            return [{"pending": self.pending}]
        return []


class MutableSentinel:
    def __init__(self, value="W"):
        self.value = value

    def digest(self):
        return hashlib.sha256(self.value.encode("utf-8")).hexdigest()

    def restore(self, saved):
        self.value = saved[1]


def identity_document(*, databases=("mega2",), bound=True):
    entries = {}
    for index, database in enumerate(databases):
        oid = 16391 + index
        entries[database] = {
            "datname": database,
            "oid": oid,
            "database_oid": oid,
            "namespace_database_oid": oid,
            "namespace_database_name": database,
            "source_fingerprint": "fp-%s-%d" % (database, oid),
            "system_identifier": SYSTEM_ID,
            "mst2_metadata_namespace": True,
            "mst2_metadata_family_identity": True,
            "has_mst2_physical_identity_binding": True,
            "qualified_metadata_family": {
                "database": database,
                "database_oid": oid,
                "table": "storage_route_metadata_family",
                "trigger": "mst2_metadata_family_identity_binding",
                "bound": bound,
            },
        }
    return {
        "schema": br.PG_IDENTITY_SCHEMA,
        "captured_at": "2026-12-17T00:00:00Z",
        "system_identifier": SYSTEM_ID,
        "has_mst2_physical_identity_binding": True,
        "databases": entries,
    }


def plant_archive_anchor(path):
    """Write the `.sha256` index anchor a published backup carries beside its archive."""
    index_sha = None
    with tarfile.open(str(path), "r:gz") as archive:
        for member in archive:
            if member.name == "manifest.json":
                index_sha = hashlib.sha256(archive.extractfile(member).read()).hexdigest()
                break
    if index_sha is None:
        raise AssertionError("archive fixture %s has no manifest.json" % path)
    body = json.dumps({
        "schema": br.ARCHIVE_ANCHOR_SCHEMA,
        "archive_sha256": hashlib.sha256(Path(path).read_bytes()).hexdigest(),
        "index_sha256": index_sha,
    }, indent=2, sort_keys=True) + "\n"
    br.write_private_file(br.archive_anchor_path(path), body)


def write_backup(path, *, project="mega2", pg_generation=5, storage_generation=5,
                 prepared_xacts=0, bound=True, dump=b"mega2-dump", omit_storage=False,
                 generation_text=None):
    extra = {
        "project": project,
        "pg_generation": pg_generation if generation_text is None else generation_text,
        "prepared_xacts": prepared_xacts,
        "deployment_id": "dep-0001",
    }
    if not omit_storage:
        extra["storage_generation"] = storage_generation
    members = [
        {"name": mg.EXPORT_IDENTITY_MEMBER, "data": json.dumps(identity_document(bound=bound), sort_keys=True)},
    ]
    if dump is not None:
        members.append({"name": "db/mega2.dump", "data": dump})
    br.write_archive(path, members, extra=extra)
    plant_archive_anchor(path)
    return Path(path)


def header_fields(**overrides):
    fields = {
        "source_deployment_id": "dep-0001",
        "source_generation": 4,
        "freeze_seq": 2,
        "source_grant_pubkey_pem": "pem",
        "source_grant_key_sha256": "ab" * 32,
    }
    fields.update(overrides)
    return fields


def probes():
    return {"pg": MutableSentinel("P"), "redis": MutableSentinel("R"), "rustfs": MutableSentinel("S")}


def open_export(out_dir):
    bundle = json.loads((Path(out_dir) / mg.EXPORT_BUNDLE_MEMBER).read_text(encoding="utf-8"))
    return mg.open_bundle(
        envelope={"header": bundle["header"], "raw_ciphertext": bytes.fromhex(bundle["raw_ciphertext"])},
        passphrase=PASSPHRASE,
        probe=SALTED_PROBE,
    )


def payload_members(plaintext):
    bodies = {}
    with tarfile.open(fileobj=io.BytesIO(plaintext), mode="r:") as archive:
        for member in archive:
            bodies[member.name] = archive.extractfile(member).read()
    return bodies


def cli_env(home):
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "TMPDIR": str(home),
        "MEGA2_DEPLOY_DIR": str(home),
        "PYTHONDONTWRITEBYTECODE": "1",
    }


def run_public(args, home):
    return subprocess.run(
        [str(SCRIPT), "--non-interactive", *args],
        cwd=str(_ROOT),
        env=cli_env(home),
        capture_output=True,
        text=True,
        check=False,
    )


def combined(proc):
    return (proc.stdout or "") + (proc.stderr or "")


def install_grant_key(home):
    root = Path(home) / "secrets" / "mega2"
    root.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    mg.write_grant_key_file(root / mg.GRANT_KEY_NAME, bytes(range(32)))
    return root


class D114DrillExportTests(unittest.TestCase):
    def test_dl114_from_backup_seals_identity_and_verified_members(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = write_backup(Path(tmp) / "backup.tar.gz", dump=b"verified-dump")
            out_dir = Path(tmp) / "export"
            out_dir.mkdir()
            result = mg.run_drill_export(
                options={"intent": "drill", "from_backup": str(archive)},
                out_dir=out_dir,
                project="mega2",
                passphrase=PASSPHRASE,
                master_salt=MASTER_SALT,
                enc_salt=ENC_SALT,
                probe=SALTED_PROBE,
                payload=b"UNRELATED",
                header_fields=header_fields(source_generation=4),
                tx_id="tx-backup",
            )
            self.assertEqual(result["bundle_kind"], "drill")
            self.assertEqual(result["source"], "from_backup")
            self.assertEqual(result["generation"], 5)
            header = json.loads((out_dir / mg.EXPORT_HEADER_MEMBER).read_text(encoding="utf-8"))
            self.assertEqual(header["bundle_kind"], "drill")
            self.assertEqual(header["source_generation"], 5)
            self.assertEqual(header["kdf_iters"], 600000)
            opened = open_export(out_dir)
            self.assertNotEqual(opened, b"UNRELATED")
            members = payload_members(opened)
            self.assertIn(mg.EXPORT_IDENTITY_MEMBER, members)
            self.assertEqual(members["db/mega2.dump"], b"verified-dump")
            identity = json.loads(members[mg.EXPORT_IDENTITY_MEMBER].decode("utf-8"))
            family = identity["databases"]["mega2"]["qualified_metadata_family"]
            self.assertEqual(family["table"], "storage_route_metadata_family")
            self.assertIs(family["bound"], True)
            for name in (mg.EXPORT_IDENTITY_MEMBER, mg.EXPORT_HEADER_MEMBER, mg.EXPORT_BUNDLE_MEMBER):
                self.assertEqual(stat.S_IMODE((out_dir / name).stat().st_mode), 0o600)

    def test_dl114_public_cli_from_backup_writes_drill_bundle(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            install_grant_key(home)
            archive = write_backup(home / "backup.tar.gz")
            secret = home / "pass.txt"
            secret.write_bytes(PASSPHRASE + b"\n")
            os.chmod(secret, 0o600)
            out_dir = home / "out"
            proc = run_public(
                [
                    "migrate", "export", "--intent=drill",
                    "--from-backup", str(archive),
                    "--output-dir", str(out_dir),
                    "--passphrase-file", str(secret),
                ],
                home,
            )
            text = combined(proc)
            self.assertEqual(proc.returncode, 0, text)
            self.assertNotIn(PASSPHRASE.decode("utf-8"), text)
            self.assertNotIn("MIGRATE_DRIVERS_REQUIRED", text)
            self.assertNotIn("MIGRATE_EXPORT_NOT_YET_ENABLED", text)
            result = json.loads(proc.stdout)
            self.assertEqual(result["bundle_kind"], "drill")
            self.assertTrue((out_dir / mg.EXPORT_BUNDLE_MEMBER).is_file())
            bundle = json.loads((out_dir / mg.EXPORT_BUNDLE_MEMBER).read_text(encoding="utf-8"))
            opened = mg.open_bundle(
                envelope={"header": bundle["header"], "raw_ciphertext": bytes.fromhex(bundle["raw_ciphertext"])},
                passphrase=PASSPHRASE,
            )
            members = payload_members(opened)
            identity = json.loads(members[mg.EXPORT_IDENTITY_MEMBER].decode("utf-8"))
            self.assertIs(identity["databases"]["mega2"]["qualified_metadata_family"]["bound"], True)
            self.assertEqual(members["db/mega2.dump"], b"mega2-dump")

    def test_dl114_corrupt_foreign_and_manifest_only_backups_produce_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            good = write_backup(Path(tmp) / "good.tar.gz")
            corrupt = Path(tmp) / "corrupt.tar.gz"
            raw = bytearray(good.read_bytes())
            raw[len(raw) // 2] ^= 0xFF
            corrupt.write_bytes(bytes(raw))
            os.chmod(corrupt, 0o600)
            truncated = Path(tmp) / "truncated.tar.gz"
            truncated.write_bytes(good.read_bytes()[:40])
            os.chmod(truncated, 0o600)
            manifest_only = Path(tmp) / "manifest-only.tar.gz"
            br.write_archive(
                manifest_only,
                [{"name": mg.EXPORT_IDENTITY_MEMBER, "data": json.dumps(identity_document())}],
                extra={"project": "mega2", "pg_generation": 5, "storage_generation": 5, "prepared_xacts": 0},
            )
            plant_archive_anchor(manifest_only)
            foreign = write_backup(Path(tmp) / "foreign.tar.gz", project="other-project")
            accepted = 0
            produced = 0
            for archive, code in (
                (corrupt, "DRILL_BACKUP_INVALID"),
                (truncated, "DRILL_BACKUP_INVALID"),
                (manifest_only, "DRILL_BACKUP_INVALID"),
                (foreign, "DRILL_BACKUP_PROJECT_MISMATCH"),
            ):
                out_dir = Path(tmp) / ("out-" + archive.name)
                out_dir.mkdir()
                (out_dir / "keep.txt").write_text("keep", encoding="utf-8")
                before = mg.export_destination_state(out_dir)
                err = io.StringIO()
                rc = mg.migrate_cli(
                    ["export", "--intent=drill", "--from-backup", str(archive), "--output-dir", str(out_dir)],
                    out=io.StringIO(),
                    err=err,
                    drivers={
                        "passphrase": PASSPHRASE,
                        "master_salt": MASTER_SALT,
                        "enc_salt": ENC_SALT,
                        "probe": SALTED_PROBE,
                        "header_fields": header_fields(),
                        "project": "mega2",
                    },
                )
                if rc == 0:
                    accepted += 1
                if mg.export_destination_state(out_dir) != before:
                    produced += 1
                self.assertEqual(rc, 2, archive.name)
                self.assertIn(code, err.getvalue(), archive.name)
                self.assertEqual((out_dir / "keep.txt").read_text(encoding="utf-8"), "keep")
            self.assertEqual(accepted + produced, 0)

    def test_dl114_tail_prepared_xacts_refusal_and_late_row_block_publication(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "export"
            out_dir.mkdir()
            (out_dir / "keep.txt").write_text("keep", encoding="utf-8")
            before = mg.export_destination_state(out_dir)
            pg = IdentityPg(("mega2",), pending=1)
            with self.assertRaises(mg.MigrateError) as caught:
                mg.run_drill_export(
                    options={"intent": "drill", "quiesce_briefly": True},
                    out_dir=out_dir,
                    pg=pg,
                    managed_dbs=("mega2",),
                    passphrase=PASSPHRASE,
                    master_salt=MASTER_SALT,
                    enc_salt=ENC_SALT,
                    probe=SALTED_PROBE,
                    header_fields=header_fields(),
                    storage_probes=probes(),
                    pg_generation=5,
                    storage_generation=5,
                    snapshot_fn=lambda: b"snapshot",
                    tx_id="tx-tail",
                )
            self.assertEqual(caught.exception.code, "EXTERNAL_PG_PREPARED_XACTS_PRESENT")
            self.assertEqual(mg.export_destination_state(out_dir), before)

            late = IdentityPg(("mega2",), pending=0)
            original = mg.seal_bundle

            def seal_then_prepare(**kwargs):
                sealed = original(**kwargs)
                late.pending = 1
                return sealed

            mg.seal_bundle = seal_then_prepare
            try:
                with self.assertRaises(mg.MigrateError) as caught_late:
                    mg.run_drill_export(
                        options={"intent": "drill", "quiesce_briefly": True},
                        out_dir=out_dir,
                        pg=late,
                        managed_dbs=("mega2",),
                        passphrase=PASSPHRASE,
                        master_salt=MASTER_SALT,
                        enc_salt=ENC_SALT,
                        probe=SALTED_PROBE,
                        header_fields=header_fields(),
                        storage_probes=probes(),
                        pg_generation=5,
                        storage_generation=5,
                        snapshot_fn=lambda: b"snapshot",
                        tx_id="tx-late",
                    )
            finally:
                mg.seal_bundle = original
            self.assertEqual(caught_late.exception.code, "EXTERNAL_PG_PREPARED_XACTS_PRESENT")
            self.assertEqual(mg.export_destination_state(out_dir), before)

    def test_dl114_quiesce_success_collects_bound_identity_inside_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "export"
            out_dir.mkdir()
            pg = IdentityPg(("mega2", "views"))
            result = mg.run_drill_export(
                options={"intent": "drill", "quiesce_briefly": True},
                out_dir=out_dir,
                pg=pg,
                managed_dbs=("mega2", "views"),
                passphrase=PASSPHRASE,
                master_salt=MASTER_SALT,
                enc_salt=ENC_SALT,
                probe=SALTED_PROBE,
                header_fields=header_fields(),
                storage_probes=probes(),
                pg_generation=5,
                storage_generation=5,
                snapshot_fn=lambda: b"quiesced-snapshot",
                tx_id="tx-quiesce",
            )
            self.assertEqual(result["bundle_kind"], "drill")
            self.assertEqual(result["source"], "quiesce_briefly")
            self.assertEqual(result["generation"], 5)
            members = payload_members(open_export(out_dir))
            identity = json.loads(members[mg.EXPORT_IDENTITY_MEMBER].decode("utf-8"))
            self.assertEqual(sorted(identity["databases"]), ["mega2", "views"])
            for database in ("mega2", "views"):
                family = identity["databases"][database]["qualified_metadata_family"]
                self.assertEqual(family["database"], database)
                self.assertIs(family["bound"], True)
            self.assertEqual(members["snapshot.bin"], b"quiesced-snapshot")
            self.assertTrue(any("pg_prepared_xacts" in sql for sql, _params in pg.queries))

    def test_dl114_quiesce_failure_restores_sentinels_and_clears_new_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "export"
            out_dir.mkdir()
            (out_dir / "keep.txt").write_text("keep", encoding="utf-8")
            before = mg.export_destination_state(out_dir)
            stores = probes()

            def failing_snapshot():
                stores["pg"].value = "P2"
                stores["redis"].value = "R2"
                stores["rustfs"].value = "S2"
                raise RuntimeError("quiesce snapshot failed mid-way")

            with self.assertRaises(RuntimeError):
                mg.run_quiesce_briefly(failing_snapshot, stores, out_dir=out_dir)
            self.assertEqual(stores["pg"].value, "P")
            self.assertEqual(stores["redis"].value, "R")
            self.assertEqual(stores["rustfs"].value, "S")
            self.assertEqual(mg.export_destination_state(out_dir), before)

            changed = probes()

            def mutating_snapshot():
                changed["redis"].value = "X"
                return b"snapshot"

            with self.assertRaises(mg.MigrateError) as caught:
                mg.run_quiesce_briefly(mutating_snapshot, changed, out_dir=out_dir)
            self.assertEqual(caught.exception.code, "DRILL_STORAGE_SENTINEL_CHANGED")
            self.assertEqual(changed["redis"].value, "R")
            self.assertEqual(mg.export_destination_state(out_dir), before)

    def test_dl114_torn_and_missing_generation_leave_export_dir_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            torn = write_backup(Path(tmp) / "torn.tar.gz", pg_generation=5, storage_generation=4)
            missing = write_backup(Path(tmp) / "missing.tar.gz", omit_storage=True)
            malformed = write_backup(Path(tmp) / "bad-gen.tar.gz", generation_text="bad")
            out_dir = Path(tmp) / "export"
            out_dir.mkdir()
            (out_dir / "keep.txt").write_text("keep", encoding="utf-8")
            before = mg.export_destination_state(out_dir)
            for archive, codes in (
                (torn, {"DRILL_CROSS_GENERATION_MISMATCH"}),
                (missing, {"DRILL_BACKUP_INVALID", "DRILL_CROSS_GENERATION_MISMATCH"}),
                (malformed, {"DRILL_BACKUP_INVALID"}),
            ):
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.run_drill_export(
                        options={"intent": "drill", "from_backup": str(archive)},
                        out_dir=out_dir,
                        project="mega2",
                        passphrase=PASSPHRASE,
                        master_salt=MASTER_SALT,
                        enc_salt=ENC_SALT,
                        probe=SALTED_PROBE,
                        header_fields=header_fields(),
                        tx_id="tx-torn",
                    )
                self.assertIn(caught.exception.code, codes)
                self.assertEqual(mg.export_destination_state(out_dir), before)
            pg = IdentityPg(("mega2",))
            with self.assertRaises(mg.MigrateError) as caught_live:
                mg.run_drill_export(
                    options={"intent": "drill", "quiesce_briefly": True},
                    out_dir=out_dir,
                    pg=pg,
                    managed_dbs=("mega2",),
                    passphrase=PASSPHRASE,
                    master_salt=MASTER_SALT,
                    enc_salt=ENC_SALT,
                    probe=SALTED_PROBE,
                    header_fields=header_fields(),
                    storage_probes=probes(),
                    pg_generation=5,
                    storage_generation=4,
                    snapshot_fn=lambda: b"snapshot",
                    tx_id="tx-live-torn",
                )
            self.assertEqual(caught_live.exception.code, "DRILL_CROSS_GENERATION_MISMATCH")
            self.assertEqual(mg.export_destination_state(out_dir), before)
            with self.assertRaises(mg.MigrateError) as caught_missing_live:
                mg.run_drill_export(
                    options={"intent": "drill", "quiesce_briefly": True},
                    out_dir=out_dir,
                    pg=pg,
                    managed_dbs=("mega2",),
                    passphrase=PASSPHRASE,
                    master_salt=MASTER_SALT,
                    enc_salt=ENC_SALT,
                    probe=SALTED_PROBE,
                    header_fields=header_fields(),
                    storage_probes=probes(),
                    snapshot_fn=lambda: b"snapshot",
                    tx_id="tx-missing-gen",
                )
            self.assertIn(
                caught_missing_live.exception.code,
                {"DRILL_BACKUP_INVALID", "DRILL_CROSS_GENERATION_MISMATCH"},
            )
            self.assertEqual(mg.export_destination_state(out_dir), before)

    def test_dl114_project_is_resolved_once_for_public_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            key_root = home / "secrets" / "blue"
            key_root.mkdir(parents=True)
            key_root.chmod(0o700)
            mg.write_grant_key_file(key_root / mg.GRANT_KEY_NAME, bytes(range(32)))
            secret = home / "pass.txt"
            secret.write_bytes(PASSPHRASE + b"\n")
            secret.chmod(0o600)
            foreign = write_backup(home / "foreign.tar.gz", project="mega2")
            own = write_backup(home / "own.tar.gz", project="blue")
            env = dict(cli_env(home), MEGA2_PROJECT="blue")
            for archive, expected in ((foreign, 2), (own, 0)):
                out_dir = home / ("out-" + archive.stem)
                proc = subprocess.run(
                    [str(SCRIPT), "--non-interactive", "migrate", "export", "--intent=drill",
                     "--from-backup", str(archive), "--output-dir", str(out_dir),
                     "--passphrase-file", str(secret)],
                    cwd=str(_ROOT), env=env, capture_output=True, text=True, check=False,
                )
                self.assertEqual(proc.returncode, expected, combined(proc))
                if expected == 2:
                    self.assertIn("DRILL_BACKUP_PROJECT_MISMATCH", combined(proc))
                    self.assertFalse((out_dir / mg.EXPORT_BUNDLE_MEMBER).exists())
                else:
                    self.assertTrue((out_dir / mg.EXPORT_BUNDLE_MEMBER).is_file())

    def test_dl114_contradictory_family_and_missing_counts_fail_closed(self):
        document = identity_document()
        entry = document["databases"]["mega2"]
        entry["qualified_metadata_family"]["database"] = "views"
        with self.assertRaises(mg.MigrateError) as caught:
            mg._identity_from_backup(document)
        self.assertEqual(caught.exception.code, "PG_IDENTITY_QUALIFIED_FAMILY_MISSING")
        document = identity_document()
        document["databases"]["mega2"]["qualified_metadata_family"]["database_oid"] = 999
        with self.assertRaises(mg.MigrateError):
            mg._identity_from_backup(document)
        for rows in ([], [{}]):
            pg = IdentityPg()
            pg.query = lambda _sql, _params=(), rows=rows: rows
            with self.assertRaises(mg.MigrateError) as caught:
                mg.export_tail_prepared_xacts(pg, ("mega2",))
            self.assertEqual(caught.exception.code, "EXTERNAL_PG_PREPARED_XACTS_UNKNOWN")

    def test_dl114_failed_export_preserves_other_writers_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = write_backup(Path(tmp) / "backup.tar.gz")
            out_dir = Path(tmp) / "export"
            out_dir.mkdir()
            original = mg.seal_bundle

            def concurrent(**kwargs):
                for name in (mg.EXPORT_IDENTITY_MEMBER, mg.EXPORT_HEADER_MEMBER, mg.EXPORT_BUNDLE_MEMBER):
                    (out_dir / name).write_bytes(b"other-writer")
                (out_dir / "users-notes.txt").write_text("keep", encoding="utf-8")
                return original(**kwargs)

            mg.seal_bundle = concurrent
            try:
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.run_drill_export(
                        options={"intent": "drill", "from_backup": str(archive)}, out_dir=out_dir,
                        project="mega2", passphrase=PASSPHRASE, master_salt=MASTER_SALT,
                        enc_salt=ENC_SALT, probe=SALTED_PROBE, header_fields=header_fields(),
                    )
            finally:
                mg.seal_bundle = original
            self.assertEqual(caught.exception.code, "EXPORT_DESTINATION_EXISTS")
            self.assertEqual((out_dir / "users-notes.txt").read_text(encoding="utf-8"), "keep")
            self.assertEqual((out_dir / mg.EXPORT_BUNDLE_MEMBER).read_bytes(), b"other-writer")

    def test_dl114_ingested_bytes_must_match_verified_digests(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = write_backup(Path(tmp) / "a.tar.gz", dump=b"dump-a")
            second = write_backup(Path(tmp) / "b.tar.gz", dump=b"dump-b")
            real = mg._archive_member_bytes
            mg._archive_member_bytes = lambda _path: real(second)
            try:
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.validate_drill_backup(first, project="mega2")
            finally:
                mg._archive_member_bytes = real
            self.assertEqual(caught.exception.code, "DRILL_BACKUP_INVALID")

    def test_dl114_restore_attempts_all_stores_and_preserves_failure(self):
        stores = probes()
        calls = []
        for name, probe in stores.items():
            original = probe.restore
            def wrapped(saved, name=name, original=original):
                calls.append(name)
                if name == "pg":
                    raise OSError("pg restore failed")
                return original(saved)
            probe.restore = wrapped
        with self.assertRaises(mg.MigrateError) as caught:
            mg.run_quiesce_briefly(lambda: (_ for _ in ()).throw(RuntimeError("boom")), stores,
                                   out_dir=Path(tempfile.mkdtemp()))
        self.assertEqual(caught.exception.code, "DRILL_STORAGE_RESTORE_FAILED")
        self.assertEqual(set(calls), {"pg", "redis", "rustfs"})
        self.assertEqual(stores["redis"].value, "R")
        self.assertEqual(stores["rustfs"].value, "S")

    def test_dl114_seal_failure_restores_and_publication_waits_for_tail(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "export"
            out_dir.mkdir()
            stores = probes()
            original = mg.seal_bundle

            def fail_seal(**kwargs):
                stores["rustfs"].value = "MUT"
                raise OSError("seal failed")

            mg.seal_bundle = fail_seal
            try:
                with self.assertRaises(OSError):
                    mg.run_drill_export(
                        options={"intent": "drill", "quiesce_briefly": True}, out_dir=out_dir,
                        pg=IdentityPg(), managed_dbs=("mega2",), passphrase=PASSPHRASE,
                        master_salt=MASTER_SALT, enc_salt=ENC_SALT, probe=SALTED_PROBE,
                        header_fields=header_fields(), storage_probes=stores,
                        pg_generation=5, storage_generation=5, snapshot_fn=lambda: b"snapshot",
                    )
            finally:
                mg.seal_bundle = original
            self.assertEqual(stores["rustfs"].value, "S")
            self.assertEqual(mg.export_destination_state(out_dir), {})

            class LatePg(IdentityPg):
                def __init__(self):
                    super().__init__()
                    self.count = 0

                def query(self, sql, params=()):
                    if "pg_prepared_xacts" in sql:
                        self.count += 1
                        return [{"pending": 0 if self.count == 1 else 1}]
                    return super().query(sql, params)

            with self.assertRaises(mg.MigrateError) as caught:
                mg.run_drill_export(
                    options={"intent": "drill", "quiesce_briefly": True}, out_dir=out_dir,
                    pg=LatePg(), managed_dbs=("mega2",), passphrase=PASSPHRASE,
                    master_salt=MASTER_SALT, enc_salt=ENC_SALT, probe=SALTED_PROBE,
                    header_fields=header_fields(), storage_probes=probes(),
                    pg_generation=5, storage_generation=5, snapshot_fn=lambda: b"snapshot",
                )
            self.assertEqual(caught.exception.code, "EXTERNAL_PG_PREPARED_XACTS_PRESENT")
            self.assertEqual(mg.export_destination_state(out_dir), {})

    def test_dl114_generation_change_and_missing_generation_use_one_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(mg.MigrateError) as caught:
                mg.run_drill_export(
                    options={"intent": "drill", "quiesce_briefly": True}, out_dir=Path(tmp) / "out",
                    pg=IdentityPg(), managed_dbs=("mega2",), passphrase=PASSPHRASE,
                    master_salt=MASTER_SALT, enc_salt=ENC_SALT, probe=SALTED_PROBE,
                    header_fields=header_fields(), storage_probes=probes(),
                    pg_generation=5, storage_generation=5, snapshot_fn=lambda: b"snapshot",
                    generation_reader=lambda: {"pg": 6, "storage": 6},
                )
            self.assertEqual(caught.exception.code, "DRILL_CROSS_GENERATION_MISMATCH")
            missing = write_backup(Path(tmp) / "missing.tar.gz", omit_storage=True)
            with self.assertRaises(mg.MigrateError) as caught:
                mg.validate_drill_backup(missing, project="mega2")
            self.assertEqual(caught.exception.code, "DRILL_CROSS_GENERATION_MISMATCH")

    def test_dl114_public_quiesce_uses_wired_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            install_grant_key(home)
            secret = home / "pass.txt"
            secret.write_bytes(PASSPHRASE + b"\n")
            secret.chmod(0o600)
            calls = []
            drivers = {
                "pg": IdentityPg(), "managed_dbs": ("mega2",),
                "storage_probes": probes(), "pg_generation": 5, "storage_generation": 5,
                "snapshot_fn": lambda: b"public-quiesce",
                "quiesce": lambda: calls.append("quiesce"),
                "resume": lambda: calls.append("resume"),
                "master_salt": MASTER_SALT, "enc_salt": ENC_SALT, "probe": SALTED_PROBE,
                "header_fields": header_fields(),
            }
            original = mg._default_quiesce_drivers
            mg._default_quiesce_drivers = lambda _root, _drivers: dict(drivers)
            out, err = io.StringIO(), io.StringIO()
            try:
                rc = mg.export_command({
                    "intent": "drill", "quiesce_briefly": True,
                    "output_dir": str(home / "out"), "passphrase_file": str(secret),
                }, drivers={}, out=out, err=err)
            finally:
                mg._default_quiesce_drivers = original
            self.assertEqual(rc, 0, err.getvalue())
            self.assertEqual(calls, ["quiesce", "resume"])
            self.assertEqual(json.loads(out.getvalue())["source"], "quiesce_briefly")

    def test_dl114_shell_adapter_enforces_passphrase_mode_and_single_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            install_grant_key(home)
            archive = write_backup(home / "backup.tar.gz")
            secret = home / "pass.txt"
            secret.write_bytes(PASSPHRASE + b"\n")
            secret.chmod(0o644)
            command = (
                'bash "$1" migrate export --intent=drill --from-backup "$2" '
                '--output-dir "$3" --passphrase-file "$4"'
            )
            proc = subprocess.run(
                ["bash", "-c", command, "dl114", str(_ROOT / "scripts/deploy_local/sh_40_ops.sh"),
                 str(archive), str(home / "out"), str(secret)],
                cwd=str(_ROOT), env=cli_env(home), capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 2)
            self.assertIn("PASSPHRASE_FILE_PERMISSIONS", combined(proc))
            self.assertFalse((home / "out" / mg.EXPORT_BUNDLE_MEMBER).exists())

    def test_dl114_bare_drill_and_cutover_cli_codes(self):
        out = io.StringIO()
        err = io.StringIO()
        code = mg.migrate_cli(["export", "--intent=drill"], out=out, err=err)
        self.assertEqual(code, 2)
        self.assertIn("DRILL_CONSISTENT_SOURCE_REQUIRED", err.getvalue())
        self.assertNotIn("MIGRATE_EXPORT_NOT_YET_ENABLED", err.getvalue())
        err_cutover = io.StringIO()
        code_cutover = mg.migrate_cli(["export", "--intent=cutover"], out=io.StringIO(), err=err_cutover)
        self.assertEqual(code_cutover, 2)
        self.assertEqual(json.loads(err_cutover.getvalue())["error"]["code"], "CUTOVER_BUNDLE_REQUIRED")
        self.assertNotIn("MIGRATE_CUTOVER_NOT_YET_ENABLED", err_cutover.getvalue())
        self.assertEqual(out.getvalue(), "")
        with mock.patch.object(mg, "MIGRATE_CUTOVER_EXPORT_CLI_OPEN", False):
            closed = io.StringIO()
            self.assertEqual(mg.migrate_cli(["export", "--intent=cutover"], out=out, err=closed), 2)
            self.assertEqual(json.loads(closed.getvalue())["error"]["code"], "MIGRATE_CUTOVER_NOT_YET_ENABLED")
        with tempfile.TemporaryDirectory() as tmp:
            drill = run_public(["migrate", "export", "--intent=drill"], tmp)
            cutover = run_public(["migrate", "export", "--intent=cutover"], tmp)
        self.assertEqual(drill.returncode, 2, combined(drill))
        self.assertIn("DRILL_CONSISTENT_SOURCE_REQUIRED", combined(drill))
        self.assertNotIn("MIGRATE_EXPORT_NOT_YET_ENABLED", combined(drill))
        self.assertEqual(cutover.returncode, 2, combined(cutover))
        self.assertIn("CUTOVER_BUNDLE_REQUIRED", combined(cutover))
        self.assertNotIn("MIGRATE_CUTOVER_NOT_YET_ENABLED", combined(cutover))
        self.assertNotIn("UNKNOWN_SUBCOMMAND", combined(drill) + combined(cutover))

    def test_dl114_unbound_family_symlink_and_existing_output_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            unbound = write_backup(Path(tmp) / "unbound.tar.gz", bound=False)
            archive = write_backup(Path(tmp) / "backup.tar.gz")
            link = Path(tmp) / "backup-link.tar.gz"
            link.symlink_to(archive)
            with self.assertRaises(mg.MigrateError) as caught_link:
                mg.validate_drill_backup(link, project="mega2")
            self.assertEqual(caught_link.exception.code, "DRILL_BACKUP_INVALID")
            out_dir = Path(tmp) / "export"
            out_dir.mkdir()
            kept = out_dir / mg.EXPORT_IDENTITY_MEMBER
            kept.write_bytes(b"keep")
            before = mg.export_destination_state(out_dir)
            with self.assertRaises(mg.MigrateError) as caught_unbound:
                mg.run_drill_export(
                    options={"intent": "drill", "from_backup": str(unbound)},
                    out_dir=out_dir,
                    project="mega2",
                    passphrase=PASSPHRASE,
                    master_salt=MASTER_SALT,
                    enc_salt=ENC_SALT,
                    probe=SALTED_PROBE,
                    header_fields=header_fields(),
                    tx_id="tx-unbound",
                )
            self.assertEqual(caught_unbound.exception.code, "PG_IDENTITY_QUALIFIED_FAMILY_MISSING")
            self.assertEqual(kept.read_bytes(), b"keep")
            self.assertEqual(mg.export_destination_state(out_dir), before)
            with self.assertRaises(mg.MigrateError) as caught_exists:
                mg.run_drill_export(
                    options={"intent": "drill", "from_backup": str(archive)},
                    out_dir=out_dir,
                    project="mega2",
                    passphrase=PASSPHRASE,
                    master_salt=MASTER_SALT,
                    enc_salt=ENC_SALT,
                    probe=SALTED_PROBE,
                    header_fields=header_fields(),
                    tx_id="tx-exists",
                )
            self.assertEqual(caught_exists.exception.code, "EXPORT_DESTINATION_EXISTS")
            self.assertEqual(kept.read_bytes(), b"keep")
            document = identity_document()
            del document["databases"]["mega2"]["qualified_metadata_family"]
            with self.assertRaises(mg.MigrateError) as caught_family:
                mg.validate_freeze_pg_identity(document)
            self.assertEqual(caught_family.exception.code, "PG_IDENTITY_QUALIFIED_FAMILY_MISSING")

    def test_dl114_large_backup_member_is_not_capped_at_metadata_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            dump = b"D" * (mg.DRILL_METADATA_LIMIT + 1024)
            archive = write_backup(Path(tmp) / "large.tar.gz", dump=dump)
            out_dir = Path(tmp) / "export"
            out_dir.mkdir()
            result = mg.run_drill_export(
                options={"intent": "drill", "from_backup": str(archive)},
                out_dir=out_dir,
                project="mega2",
                passphrase=PASSPHRASE,
                master_salt=MASTER_SALT,
                enc_salt=ENC_SALT,
                probe=SALTED_PROBE,
                header_fields=header_fields(),
                tx_id="tx-large",
            )
            self.assertEqual(result["bundle_kind"], "drill")
            members = payload_members(open_export(out_dir))
            self.assertEqual(members["db/mega2.dump"], dump)
            self.assertGreater(len(members["db/mega2.dump"]), mg.DRILL_METADATA_LIMIT)


if __name__ == "__main__":
    unittest.main()
