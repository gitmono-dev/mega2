"""Wave 5D Part 2: DL-114 drill export identity, tail 2PC and cross-generation guard."""
import copy
import hashlib
import io
import json
import os
import time
import signal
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


class IdentityPg:
    """Answers identity catalogs and the managed prepared-transaction count."""

    def __init__(self, managed_dbs=("mega2",), *, pending=0, oid=16391):
        self.managed_dbs = list(managed_dbs)
        self.pending = int(pending)
        self.oid = int(oid)
        self.queries = []

    database = "postgres"

    def for_database(self, database):
        session = copy.copy(self)
        session.database = database
        return session

    def query(self, sql, params=()):
        self.queries.append((sql, tuple(params)))
        answer = mst2_identity_answer(sql, tuple(params), self.database, oid=self.oid, system_id=SYSTEM_ID)
        if answer is not None:
            return answer
        if "pg_prepared_xacts" in sql:
            return [{"pending": self.pending}]
        return []


class CounterPg(IdentityPg):
    inserted = 7

    def query(self, sql, params=()):
        if sql == mg.FROZEN_STATS_SQL:
            return [{"datname": name, "tup_inserted": self.inserted, "tup_updated": 0, "tup_deleted": 0,
                     "stats_reset": None} for name in params[0]]
        return super().query(sql, params)


class QuiesceDocker:
    """Pause semantics of the real daemon: `exec` on a paused container is refused."""

    services = {"c-mega2": "mega2", "c-redis": "redis", "c-rustfs": "rustfs", "c-collab": "megaui-collab",
                "c-postgres": "postgres", "c-held": "operator-held"}

    def __init__(self, marker=None):
        self.status = {cid: "running" for cid in self.services}
        self.status["c-held"] = "paused"
        self.trees = {"c-redis": "a" * 64, "c-rustfs": "a" * 64}
        self.marker = marker
        self.calls = []
        self.fail = None
        self.on_snapshot = None
        self.at_snapshot = None

    def snapshot(self):
        self.at_snapshot = dict(self.status)
        if self.on_snapshot:
            self.on_snapshot()
        return b"pg-dump"

    def run(self, argv):
        argv = list(argv)
        self.calls.append(argv)
        if self.fail == (argv[0], argv[-1]):
            return 1, "", "injected"
        if argv[0] == "ps":
            assert "label=com.docker.compose.project=mega2" in argv and "status=running" in argv, argv
            return 0, "".join("%s\t%s\n" % (cid, name) for cid, name in self.services.items()
                              if self.status[cid] == "running"), ""
        if argv[0] in ("pause", "unpause"):
            wanted, after = ("running", "paused") if argv[0] == "pause" else ("paused", "running")
            if self.status[argv[1]] != wanted:
                return 1, "", "container is %s" % self.status[argv[1]]
            self.status[argv[1]] = after
            return 0, "", ""
        if argv[0] == "inspect":
            return 0, (self.status[argv[-1]] if "Status" in argv[2] else "sha256:redis") + "\n", ""
        if argv[0] == "run":
            assert argv[argv.index("--entrypoint") + 2] == "sha256:redis", argv
            cid = argv[argv.index("--volumes-from") + 1].split(":")[0]
            script, target = argv[argv.index("-c") + 1], argv[-1]
            if script == mg.STORE_MEMBER_SCRIPT:
                assert (cid, target) == ("c-mega2", "/var/lib/mega2/.mega2-authority.json"), argv
                return 0, "absent\n" if self.marker is None else self.marker, ""
            assert script == mg.STORE_TREE_DIGEST_SCRIPT and target == "/data", argv
            return 0, self.trees[cid] + "  -\n", ""
        raise AssertionError("unexpected docker call %s" % argv)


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
                "table": "mst2_metadata_family_identity",
                "trigger": "mst2_metadata_identity_immutable",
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
            self.assertEqual(family["table"], "mst2_metadata_family_identity")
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

    def quiesce_env(self, *, generation=0, marker=None):
        """A deployment whose Docker daemon models pause, exec refusal and sidecar reads."""
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        home = Path(holder.name)
        root = install_grant_key(home)
        document = mg.mf.new_manifest("dep-0001", "mega2", str(root), generation=generation)
        (root / mg.mf.MANIFEST_NAME).write_text(json.dumps(document), encoding="utf-8")
        docker = QuiesceDocker(marker=marker)
        pg = CounterPg()
        drivers = {
            "quiesce_docker": docker, "pg": pg, "dsn": "postgresql://u:p@db/mega2", "project": "mega2",
            "authority_root": str(root), "passphrase": PASSPHRASE,
            "probe": SALTED_PROBE, "header_fields": header_fields(),
            "snapshot_fn": lambda: docker.snapshot(),
        }
        return home, docker, pg, drivers

    def quiesce_export(self, home, drivers):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(mg, "migrate_export_authority", lambda *args, **kwargs: {}), \
                mock.patch.object(mg, "STATS_WINDOW_SECONDS", 0):
            rc = mg.export_command(
                {"intent": "drill", "quiesce_briefly": True, "output_dir": str(home / "out")},
                drivers=drivers, out=out, err=err,
            )
        return rc, err.getvalue()

    def test_dl114_default_quiesce_pauses_the_project_and_publishes_after_resume(self):
        home, docker, _pg, drivers = self.quiesce_env()
        published = []
        original = mg._publish_export_members

        def publish(*args, **kwargs):
            published.append(dict(docker.status))
            return original(*args, **kwargs)

        with mock.patch.object(mg, "_publish_export_members", publish):
            rc, err = self.quiesce_export(home, drivers)
        self.assertEqual(rc, 0, err)
        # Snapshot under pause, publication after every service runs again.
        self.assertEqual(docker.at_snapshot, {
            "c-collab": "paused", "c-mega2": "paused", "c-redis": "paused", "c-rustfs": "paused",
            "c-postgres": "running", "c-held": "paused",
        })
        self.assertEqual(published, [dict(docker.at_snapshot, **{
            "c-collab": "running", "c-mega2": "running", "c-redis": "running", "c-rustfs": "running",
        })])
        self.assertEqual(payload_members(open_export(home / "out"))["snapshot.bin"], b"pg-dump")
        self.assertFalse([argv for argv in docker.calls if argv[0] == "exec"])
        sidecars = [argv for argv in docker.calls if argv[0] == "run"]
        self.assertTrue(sidecars)
        for argv in sidecars:
            self.assertEqual(argv[argv.index("--network") + 1], "none")
            self.assertTrue(argv[argv.index("--volumes-from") + 1].endswith(":ro"))
            self.assertEqual(argv[argv.index("--pull") + 1], "never")

    def test_dl114_default_quiesce_covers_the_views_database_everywhere(self):
        """The default driver set, with no `managed_dbs` supplied by the caller."""

        class ViewsPg(CounterPg):
            pending_views = 0

            def query(self, sql, params=()):
                if sql == mg.VIEWS_DATABASE_SQL:
                    return [{"datname": "views"}]
                if "pg_prepared_xacts" in sql:
                    self.queries.append((sql, tuple(params)))
                    named = {name for item in params for name in (item if isinstance(item, (list, tuple)) else [item])}
                    return [{"pending": self.pending_views if "views" in named else 0}]
                return super().query(sql, params)

        def dumped(docker, only=None):
            def dump(dsn, database=None):
                self.assertEqual(dsn, "postgresql://u:p@db/mega2")
                docker.snapshot()
                return b"" if database == only else ("dump of %s" % database).encode()
            return dump

        for late, empty, code in ((False, None, None), (True, None, "EXTERNAL_PG_PREPARED_XACTS_PRESENT"),
                                  (False, "views", "DRILL_BACKUP_INVALID")):
            home, docker, _pg, drivers = self.quiesce_env()
            pg = drivers["pg"] = ViewsPg()
            drivers.pop("snapshot_fn")
            seal = mg.seal_bundle

            def seal_then_prepare(**kwargs):
                sealed = seal(**kwargs)
                pg.pending_views = int(late)
                return sealed

            with mock.patch.object(mg, "_default_pg_dump", dumped(docker, empty)), \
                    mock.patch.object(mg, "seal_bundle", seal_then_prepare):
                rc, err = self.quiesce_export(home, drivers)
            if code is not None:
                self.assertEqual((rc, json.loads(err)["error"]["code"]), (2, code))
                self.assertEqual(mg.export_destination_state(home / "out"), {})
                continue
            self.assertEqual(rc, 0, err)
            members = payload_members(open_export(home / "out"))
            self.assertEqual((members["snapshot.bin"], members["db/views.dump"]), (b"dump of mega2", b"dump of views"))
            identity = json.loads(members[mg.EXPORT_IDENTITY_MEMBER].decode("utf-8"))
            self.assertEqual(sorted(identity["databases"]), ["mega2", "views"])

    def test_dl114_default_quiesce_failures_resume_and_publish_nothing(self):
        def store_write(docker, _pg):
            docker.on_snapshot = lambda: docker.trees.update({"c-rustfs": "b" * 64})

        def pg_write(docker, pg):
            docker.on_snapshot = lambda: setattr(pg, "inserted", pg.inserted + 1)

        def pause_fails(docker, _pg):
            docker.fail = ("pause", "c-redis")

        def unpause_fails(docker, _pg):
            docker.fail = ("unpause", "c-mega2")

        def dump_fails(docker, _pg):
            def boom():
                raise mg.MigrateError("DRILL_BACKUP_INVALID", "dump failed")
            docker.on_snapshot = boom

        for prepare, code, stuck in (
            (store_write, "DRILL_STORAGE_RESTORE_FAILED", set()),
            (pg_write, "DRILL_STORAGE_RESTORE_FAILED", set()),
            (pause_fails, "DRILL_QUIESCE_FAILED", set()),
            (unpause_fails, "DRILL_RESUME_FAILED", {"c-mega2"}),
            (dump_fails, "DRILL_BACKUP_INVALID", set()),
        ):
            home, docker, pg, drivers = self.quiesce_env()
            prepare(docker, pg)
            rc, err = self.quiesce_export(home, drivers)
            self.assertEqual((rc, json.loads(err)["error"]["code"]), (2, code), prepare.__name__)
            self.assertEqual({cid for cid, state in docker.status.items() if state == "paused"}, stuck | {"c-held"})
            self.assertEqual(mg.export_destination_state(home / "out"), {})

    def test_dl114_storage_generation_comes_from_the_data_volume(self):
        def marker(**overrides):
            return json.dumps(dict({"project": "mega2", "deployment_id": "dep-0001", "generation": 5}, **overrides))

        for generation, text, code in (
            (5, marker(), None),
            (5, marker(generation=4), "DRILL_CROSS_GENERATION_MISMATCH"),
            (5, None, "DRILL_CROSS_GENERATION_MISMATCH"),
            (5, marker(deployment_id="dep-9"), "DRILL_CROSS_GENERATION_MISMATCH"),
            (5, "{", "DRILL_CROSS_GENERATION_MISMATCH"),
            (0, None, None),
        ):
            home, docker, _pg, drivers = self.quiesce_env(generation=generation, marker=text)
            rc, err = self.quiesce_export(home, drivers)
            if code is None:
                self.assertEqual(rc, 0, err)
                continue
            self.assertEqual(json.loads(err)["error"]["code"], code)
            self.assertFalse([argv for argv in docker.calls if argv[0] == "pause"])
            self.assertEqual(mg.export_destination_state(home / "out"), {})
        # A store that moves to another generation inside the window is refused too.
        home, docker, _pg, drivers = self.quiesce_env(generation=5, marker=marker())
        docker.on_snapshot = lambda: setattr(docker, "marker", marker(generation=6))
        rc, err = self.quiesce_export(home, drivers)
        self.assertEqual(json.loads(err)["error"]["code"], "DRILL_CROSS_GENERATION_MISMATCH")
        self.assertEqual(mg.export_destination_state(home / "out"), {})

    def test_dl114_producer_identity_without_family_block_is_bound_from_its_flags(self):
        document = identity_document(databases=("mega2", "views"))
        for entry in document["databases"].values():
            del entry["qualified_metadata_family"]
        for key in ("has_mst2_physical_identity_binding", "mst2_metadata_family_identity", "mst2_metadata_namespace"):
            document["databases"]["views"][key] = False
        with tempfile.TemporaryDirectory() as tmp:
            def archive(name, identity):
                path = Path(tmp) / name
                br.write_archive(path, [
                    {"name": mg.EXPORT_IDENTITY_MEMBER, "data": json.dumps(identity, sort_keys=True)},
                    {"name": "db/mega2.dump", "data": b"dump"},
                ], extra={"project": "mega2", "pg_generation": 5, "storage_generation": 5, "prepared_xacts": 0})
                plant_archive_anchor(path)
                return path

            verified = mg.validate_drill_backup(archive("producer.tar.gz", document))
            families = {name: entry["qualified_metadata_family"]["bound"]
                        for name, entry in verified["identity"]["databases"].items()}
            self.assertEqual(families, {"mega2": True, "views": False})
            mixed = copy.deepcopy(document)
            mixed["databases"]["mega2"]["mst2_metadata_family_identity"] = False
            unbound = copy.deepcopy(document)
            del unbound["databases"]["mega2"]
            unbound["has_mst2_physical_identity_binding"] = False
            with self.assertRaises(mg.MigrateError) as caught:
                mg._identity_from_backup(copy.deepcopy(unbound))
            self.assertEqual(caught.exception.code, "PG_IDENTITY_QUALIFIED_FAMILY_MISSING", caught.exception.message)
            for name, identity, code in (
                ("mixed.tar.gz", mixed, "DRILL_BACKUP_INVALID"),
                ("unbound.tar.gz", unbound, "PG_IDENTITY_QUALIFIED_FAMILY_MISSING"),
            ):
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.validate_drill_backup(archive(name, identity))
                self.assertEqual(caught.exception.code, code)

    def test_dl72_signals_wipe_plaintext_and_resume_the_paused_project(self):
        code = (
            "import json, os, sys, time\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from pathlib import Path\n"
            "from tests import test_migrate_drill_export_crossgen_and_2pc as t\n"
            "mg = t.mg\n"
            "case = t.D114DrillExportTests('quiesce_env')\n"
            "home, docker, pg, drivers = case.quiesce_env()\n"
            "out = Path(sys.argv[2])\n"
            "original = mg.seal_bundle_to_file\n"
            "def slow(**kwargs):\n"
            "    (out / 'ready').write_text(str(kwargs['plaintext_path']))\n"
            "    time.sleep(30)\n"
            "mg.seal_bundle_to_file = slow\n"
            "try:\n"
            "    case.quiesce_export(home, drivers)\n"
            "finally:\n"
            "    (out / 'state').write_text(json.dumps(docker.status))\n"
            "    case.doCleanups()\n"
        )
        for number, expected in ((signal.SIGTERM, 143), (signal.SIGINT, 130), (signal.SIGHUP, 129)):
            with tempfile.TemporaryDirectory() as tmp:
                child = subprocess.Popen(
                    [sys.executable, "-I", "-B", "-c", code, str(_ROOT / "scripts"), tmp],
                    env=cli_env(tmp), stderr=subprocess.PIPE,
                )
                ready = Path(tmp) / "ready"
                deadline = time.time() + 20
                while time.time() < deadline and not (ready.exists() and ready.read_text()):
                    time.sleep(0.02)
                plaintext = Path(ready.read_text())
                self.assertTrue(plaintext.is_file())
                child.send_signal(number)
                _out, err = child.communicate(timeout=20)
                self.assertEqual(child.returncode, expected, err.decode())
                self.assertFalse(plaintext.exists())
                self.assertEqual(sorted(path.name for path in Path(tmp).iterdir()), ["ready", "state"])
                state = json.loads((Path(tmp) / "state").read_text())
                self.assertEqual([cid for cid, status in state.items() if status == "paused"], ["c-held"])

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
