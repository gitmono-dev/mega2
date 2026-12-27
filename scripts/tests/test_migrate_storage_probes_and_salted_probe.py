"""Wave 5D Part 2: DL-119 cross-storage sentinels and the Salted__ probe."""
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
    """DL-119 pins the closed gate until DL-114 opens drill export."""
    return {
        "drill": "DRILL_CONSISTENT_SOURCE_REQUIRED",
        "cutover": "MIGRATE_CUTOVER_NOT_YET_ENABLED",
    }


def revoke_gate_expectation():
    """The current revoke-receipt gate code: closed before DL-94, receipt-required after."""
    if bool(getattr(mg, "MIGRATE_REVOKE_RECEIPT_CLI_OPEN", False)):
        return "REVOKE_RECEIPT_REQUIRED"
    return "MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED"

class FakeKvStore:
    """A frozen Redis-like store: reads work, writes are refused."""

    def __init__(self, data, *, accepts_writes=False, mutate_on_write=False):
        self.data = dict(data)
        self.accepts_writes = accepts_writes
        self.mutate_on_write = mutate_on_write
        self.puts = 0

    def snapshot(self):
        return dict(self.data)

    def get(self, key):
        return self.data.get(key)

    def put(self, key, value):
        self.puts += 1
        if self.accepts_writes:
            self.data[key] = value
            return True
        if self.mutate_on_write:
            self.data["mega2:freeze:extra"] = "mutated"
        raise PermissionError("READONLY You can't write against a read only replica")


class FakeObjectStore:
    """A frozen RustFS-like object store: reads work, writes are refused."""

    def __init__(self, objects, *, accepts_writes=False):
        self.objects = dict(objects)
        self.accepts_writes = accepts_writes
        self.puts = 0

    def snapshot(self):
        return dict(self.objects)

    def get_object(self, key):
        return self.objects.get(key)

    def put_object(self, key, value):
        self.puts += 1
        if self.accepts_writes:
            self.objects[key] = value
            return True
        raise PermissionError("object store is read-only while frozen")


def st_rdonly_statvfs(*_args):
    return type("StatVfs", (), {"f_flag": int(getattr(os, "ST_RDONLY", 1))})()


def rw_statvfs(*_args):
    return type("StatVfs", (), {"f_flag": 0})()


class D119StorageProbeTests(unittest.TestCase):
    def test_dl119_redis_sentinel_w_is_unchanged_and_writes_are_refused(self):
        redis = FakeKvStore({mg.STORAGE_SENTINEL_KEY: "W", "mega2:other": "v"})
        report = mg.probe_kv_store_sentinel(redis)
        self.assertEqual(report["store"], "redis")
        self.assertEqual(report["sentinel"], "W")
        self.assertTrue(report["write_refused"])
        self.assertTrue(report["unchanged"])
        self.assertEqual(redis.puts, 1)

    def test_dl119_redis_write_acceptance_or_snapshot_change_is_violated(self):
        accepting = FakeKvStore({mg.STORAGE_SENTINEL_KEY: "W"}, accepts_writes=True)
        with self.assertRaises(mg.MigrateError) as caught:
            mg.probe_kv_store_sentinel(accepting)
        self.assertEqual(caught.exception.code, "STORAGE_SILENCE_VIOLATED")
        mutating = FakeKvStore({mg.STORAGE_SENTINEL_KEY: "W"}, mutate_on_write=True)
        with self.assertRaises(mg.MigrateError) as caught_mutation:
            mg.probe_kv_store_sentinel(mutating)
        self.assertEqual(caught_mutation.exception.code, "STORAGE_SILENCE_VIOLATED")

    def test_dl119_rustfs_sentinel_w_is_unchanged_and_writes_are_refused(self):
        objects = FakeObjectStore({mg.STORAGE_SENTINEL_KEY: "W", "mega2:obj": "0"})
        report = mg.probe_object_store_sentinel(objects)
        self.assertEqual(report["store"], "rustfs")
        self.assertEqual(report["sentinel"], "W")
        self.assertTrue(report["write_refused"])
        self.assertTrue(report["unchanged"])
        accepting = FakeObjectStore({mg.STORAGE_SENTINEL_KEY: "W"}, accepts_writes=True)
        with self.assertRaises(mg.MigrateError) as caught:
            mg.probe_object_store_sentinel(accepting)
        self.assertEqual(caught.exception.code, "STORAGE_SILENCE_VIOLATED")

    def test_dl119_st_rdonly_group_sentinel_w_is_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            sentinel = Path(tmp) / ".mega2-frozen-sentinel"
            sentinel.write_bytes(b"W")

            def refuse_open(path, flags, mode=0o600):
                raise PermissionError("EROFS: read-only file system")

            report = mg.probe_st_rdonly_group_sentinel(
                tmp, str(sentinel), open_fn=refuse_open, statvfs=st_rdonly_statvfs,
            )
            self.assertEqual(report["store"], "st_rdonly")
            self.assertEqual(report["sentinel"], "W")
            self.assertTrue(report["write_refused"])
            self.assertTrue(report["unchanged"])

            def allow_open(path, flags, mode=0o600):
                return os.open(str(sentinel), os.O_RDONLY)

            with self.assertRaises(mg.MigrateError) as caught:
                mg.probe_st_rdonly_group_sentinel(
                    tmp, str(sentinel), open_fn=allow_open, statvfs=st_rdonly_statvfs,
                )
            self.assertEqual(caught.exception.code, "STORAGE_SILENCE_VIOLATED")
            with self.assertRaises(mg.MigrateError) as caught_rw:
                mg.probe_st_rdonly_group_sentinel(
                    tmp, str(sentinel), open_fn=refuse_open, statvfs=rw_statvfs,
                )
            self.assertEqual(caught_rw.exception.code, "STORAGE_SILENCE_VIOLATED")

    def test_dl119_cross_storage_probe_report_combines_every_driver(self):
        with tempfile.TemporaryDirectory() as tmp:
            sentinel = Path(tmp) / ".mega2-frozen-sentinel"
            sentinel.write_bytes(b"W")

            def refuse_open(path, flags, mode=0o600):
                raise PermissionError("EROFS")

            report = mg.cross_storage_silence_probes(
                redis=FakeKvStore({mg.STORAGE_SENTINEL_KEY: "W"}),
                rustfs=FakeObjectStore({mg.STORAGE_SENTINEL_KEY: "W"}),
                mount_groups=[{"mount_point": tmp, "sentinel_path": str(sentinel)}],
                open_fn=refuse_open,
                statvfs=st_rdonly_statvfs,
            )
            self.assertEqual(sorted(report), ["redis", "rustfs", "st_rdonly"])
            self.assertEqual(report["st_rdonly"][0]["sentinel"], "W")

    def test_dl119_salted_header_probe_reads_the_first_16_bytes(self):
        salt = mg.SALTED_PROBE_SALT

        def with_header(probe_salt):
            return b"Salted__" + bytes(probe_salt)[:8] + b"\x00" * 16

        def without_header(probe_salt):
            return b"\x11" * 32

        prefixed = mg.salted_header_probe(encrypt=with_header)
        self.assertTrue(prefixed["has_salted_header"])
        self.assertEqual(prefixed["header"], (b"Salted__" + salt).hex())
        bare = mg.salted_header_probe(encrypt=without_header)
        self.assertFalse(bare["has_salted_header"])
        self.assertEqual(bare["header"], "")
        self.assertNotIn("version", prefixed)
        self.assertNotIn("openssl_version", bare)
        cipher = with_header(salt)
        raw = mg.strip_salted_header(prefixed, cipher, salt)
        self.assertEqual(len(raw), 16)
        self.assertEqual(mg.restore_salted_header(prefixed, raw, salt), cipher)
        self.assertEqual(mg.restore_salted_header(bare, cipher, salt), cipher)

    def test_dl119_salted_probe_salt_mismatch_is_refused(self):
        def wrong_salt(probe_salt):
            return b"Salted__" + b"\x00" * 8 + b"\x00" * 8

        with self.assertRaises(mg.MigrateError) as caught:
            mg.salted_header_probe(encrypt=wrong_salt)
        self.assertEqual(caught.exception.code, "SALTED_PROBE_HEADER_MISMATCH")

    def test_dl119_salted_probe_uses_the_local_openssl_without_version_parsing(self):
        argv = mg.salted_probe_argv(mg.SALTED_PROBE_SALT.hex())
        self.assertEqual(argv[0], "openssl")
        self.assertIn("-S", argv)
        self.assertNotIn("version", argv)
        self.assertFalse(any(str(item).startswith("pass:") for item in argv))
        probe = mg.salted_header_probe()
        self.assertIn("has_salted_header", probe)
        self.assertEqual(probe["salt"], mg.SALTED_PROBE_SALT.hex())
        if probe["has_salted_header"]:
            self.assertEqual(probe["header"], (b"Salted__" + mg.SALTED_PROBE_SALT).hex())

    def test_dl119_export_cli_stays_closed(self):
        expectations = export_gate_expectations()
        out = io.StringIO()
        err = io.StringIO()
        code = mg.migrate_cli(["export", "--intent=drill"], out=out, err=err)
        self.assertEqual(code, 2)
        self.assertIn(expectations["drill"], err.getvalue())


if __name__ == "__main__":
    unittest.main()
