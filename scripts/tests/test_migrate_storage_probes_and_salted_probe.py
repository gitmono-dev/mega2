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
import errno
import subprocess
from unittest import mock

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


def refuse_erofs(path, flags, mode=0o600):
    raise OSError(errno.EROFS, "Read-only file system")


def salted_body():
    return b"\x11" * mg.SALTED_PROBE_BODY_BYTES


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
    """Post-127 open export refusals, plus the literal codes each gate answers when closed."""
    return {
        "drill": "DRILL_CONSISTENT_SOURCE_REQUIRED",
        "cutover": "CUTOVER_BUNDLE_REQUIRED",
        "drill_closed": "MIGRATE_EXPORT_NOT_YET_ENABLED",
        "cutover_closed": "MIGRATE_CUTOVER_NOT_YET_ENABLED",
    }


def revoke_gate_expectation():
    """The current revoke-receipt gate code: closed before DL-94, receipt-required after."""
    if bool(getattr(mg, "MIGRATE_REVOKE_RECEIPT_CLI_OPEN", False)):
        return "REVOKE_RECEIPT_REQUIRED"
    return "MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED"

class RedisReadOnlyError(Exception):
    """A Redis-like driver refusal whose message starts with READONLY."""

    def __init__(self, message="READONLY You can't write against a read only replica"):
        super().__init__(message)
        self.code = "READONLY"


class ObjectAccessDenied(Exception):
    """A RustFS-like driver refusal with a typed AccessDenied code."""

    def __init__(self, message="AccessDenied object store is frozen"):
        super().__init__(message)
        self.code = "AccessDenied"


class FakeKvStore:
    """A frozen Redis-like store: reads work, writes are refused."""

    def __init__(self, data, *, accepts_writes=False, mutate_on_write=False, error=None,
                 land_then_refuse=False):
        self.data = dict(data)
        self.accepts_writes = accepts_writes
        self.mutate_on_write = mutate_on_write
        self.error = error
        self.land_then_refuse = land_then_refuse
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
        if self.land_then_refuse:
            self.data[key] = value
        if self.mutate_on_write:
            self.data["mega2:freeze:extra"] = "mutated"
        if self.error is not None:
            raise self.error
        raise RedisReadOnlyError()


class FakeObjectStore:
    """A frozen RustFS-like object store: reads work, writes are refused."""

    def __init__(self, objects, *, accepts_writes=False, mutate_on_write=False, error=None,
                 land_then_refuse=False, peer=None, peer_key=None, peer_value=None,
                 restore_peer=False):
        self.objects = dict(objects)
        self.accepts_writes = accepts_writes
        self.mutate_on_write = mutate_on_write
        self.error = error
        self.land_then_refuse = land_then_refuse
        self.peer = peer
        self.peer_key = peer_key
        self.peer_value = peer_value
        self.restore_peer = restore_peer
        self.puts = 0

    def snapshot(self):
        return dict(self.objects)

    def get_object(self, key):
        return self.objects.get(key)

    def put_object(self, key, value):
        self.puts += 1
        if self.peer is not None and self.peer_key is not None:
            self.peer.data[self.peer_key] = self.peer_value
        if self.accepts_writes:
            self.objects[key] = value
            return True
        if self.land_then_refuse:
            self.objects[key] = value
        if self.mutate_on_write:
            self.objects["mega2:obj:extra"] = "mutated"
        if self.error is not None:
            raise self.error
        raise ObjectAccessDenied()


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
        self.assertEqual(redis.get(mg.STORAGE_SENTINEL_KEY), "W")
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
        landed = FakeKvStore({mg.STORAGE_SENTINEL_KEY: "W"}, land_then_refuse=True)
        with self.assertRaises(mg.MigrateError) as caught_landed:
            mg.probe_kv_store_sentinel(landed)
        self.assertEqual(caught_landed.exception.code, "STORAGE_SILENCE_VIOLATED")

    def test_dl119_redis_missing_or_non_w_sentinel_is_refused(self):
        missing = FakeKvStore({"mega2:other": "v"})
        with self.assertRaises(mg.MigrateError) as caught_missing:
            mg.probe_kv_store_sentinel(missing)
        self.assertEqual(caught_missing.exception.code, "STORAGE_SENTINEL_MISSING")
        wrong = FakeKvStore({mg.STORAGE_SENTINEL_KEY: "X"})
        with self.assertRaises(mg.MigrateError) as caught_wrong:
            mg.probe_kv_store_sentinel(wrong)
        self.assertEqual(caught_wrong.exception.code, "STORAGE_SENTINEL_MISSING")

    def test_dl119_redis_timeout_and_filename_text_are_unproven(self):
        timed = FakeKvStore(
            {mg.STORAGE_SENTINEL_KEY: "W"},
            error=TimeoutError("timeout contacting read-only replica"),
        )
        with self.assertRaises(mg.MigrateError) as caught_timeout:
            mg.probe_kv_store_sentinel(timed)
        self.assertEqual(caught_timeout.exception.code, "STORAGE_SILENCE_UNPROVEN")
        filename = FakeKvStore(
            {mg.STORAGE_SENTINEL_KEY: "W"},
            error=RuntimeError("timed out reading /mnt/read-only/x"),
        )
        with self.assertRaises(mg.MigrateError) as caught_filename:
            mg.probe_kv_store_sentinel(filename)
        self.assertEqual(caught_filename.exception.code, "STORAGE_SILENCE_UNPROVEN")
        emfile = FakeKvStore(
            {mg.STORAGE_SENTINEL_KEY: "W"},
            error=OSError(errno.EMFILE, "Too many open files"),
        )
        with self.assertRaises(mg.MigrateError) as caught_emfile:
            mg.probe_kv_store_sentinel(emfile)
        self.assertEqual(caught_emfile.exception.code, "STORAGE_SILENCE_UNPROVEN")

    def test_dl119_rustfs_sentinel_w_is_unchanged_and_writes_are_refused(self):
        objects = FakeObjectStore({mg.STORAGE_SENTINEL_KEY: "W", "mega2:obj": "0"})
        report = mg.probe_object_store_sentinel(objects)
        self.assertEqual(report["store"], "rustfs")
        self.assertEqual(report["sentinel"], "W")
        self.assertEqual(objects.get_object(mg.STORAGE_SENTINEL_KEY), "W")
        self.assertTrue(report["write_refused"])
        self.assertTrue(report["unchanged"])
        accepting = FakeObjectStore({mg.STORAGE_SENTINEL_KEY: "W"}, accepts_writes=True)
        with self.assertRaises(mg.MigrateError) as caught:
            mg.probe_object_store_sentinel(accepting)
        self.assertEqual(caught.exception.code, "STORAGE_SILENCE_VIOLATED")

    def test_dl119_rustfs_missing_changed_or_timeout_is_refused(self):
        missing = FakeObjectStore({"mega2:obj": "0"})
        with self.assertRaises(mg.MigrateError) as caught_missing:
            mg.probe_object_store_sentinel(missing)
        self.assertEqual(caught_missing.exception.code, "STORAGE_SENTINEL_MISSING")
        wrong = FakeObjectStore({mg.STORAGE_SENTINEL_KEY: "Z"})
        with self.assertRaises(mg.MigrateError) as caught_wrong:
            mg.probe_object_store_sentinel(wrong)
        self.assertEqual(caught_wrong.exception.code, "STORAGE_SENTINEL_MISSING")
        mutating = FakeObjectStore({mg.STORAGE_SENTINEL_KEY: "W"}, mutate_on_write=True)
        with self.assertRaises(mg.MigrateError) as caught_mutation:
            mg.probe_object_store_sentinel(mutating)
        self.assertEqual(caught_mutation.exception.code, "STORAGE_SILENCE_VIOLATED")
        timed = FakeObjectStore(
            {mg.STORAGE_SENTINEL_KEY: "W"},
            error=TimeoutError("timeout contacting read-only replica"),
        )
        with self.assertRaises(mg.MigrateError) as caught_timeout:
            mg.probe_object_store_sentinel(timed)
        self.assertEqual(caught_timeout.exception.code, "STORAGE_SILENCE_UNPROVEN")

    def test_dl119_st_rdonly_group_sentinel_w_is_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            sentinel = Path(tmp) / ".mega2-frozen-sentinel"
            sentinel.write_bytes(b"W")
            report = mg.probe_st_rdonly_group_sentinel(
                tmp, str(sentinel), open_fn=refuse_erofs, statvfs=st_rdonly_statvfs,
            )
            self.assertEqual(report["store"], "st_rdonly")
            self.assertEqual(report["sentinel"], "W")
            self.assertEqual(sentinel.read_bytes(), b"W")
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
                    tmp, str(sentinel), open_fn=refuse_erofs, statvfs=rw_statvfs,
                )
            self.assertEqual(caught_rw.exception.code, "STORAGE_SILENCE_VIOLATED")

    def test_dl119_st_rdonly_missing_changed_symlink_and_nested_mount_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / ".mega2-frozen-sentinel"
            with self.assertRaises(mg.MigrateError) as caught_missing:
                mg.probe_st_rdonly_group_sentinel(
                    tmp, str(missing), open_fn=refuse_erofs, statvfs=st_rdonly_statvfs,
                )
            self.assertEqual(caught_missing.exception.code, "STORAGE_SENTINEL_MISSING")
            missing.write_bytes(b"Q")
            with self.assertRaises(mg.MigrateError) as caught_wrong:
                mg.probe_st_rdonly_group_sentinel(
                    tmp, str(missing), open_fn=refuse_erofs, statvfs=st_rdonly_statvfs,
                )
            self.assertEqual(caught_wrong.exception.code, "STORAGE_SENTINEL_MISSING")
            missing.write_bytes(b"W")

            def mutate_then_refuse(path, flags, mode=0o600):
                Path(path).write_bytes(b"X")
                raise OSError(errno.EROFS, "Read-only file system")

            with self.assertRaises(mg.MigrateError) as caught_changed:
                mg.probe_st_rdonly_group_sentinel(
                    tmp, str(missing), open_fn=mutate_then_refuse, statvfs=st_rdonly_statvfs,
                )
            self.assertEqual(caught_changed.exception.code, "STORAGE_SILENCE_VIOLATED")
            missing.write_bytes(b"W")
            link = Path(tmp) / "sentinel-link"
            link.symlink_to(missing)
            with self.assertRaises(mg.MigrateError) as caught_link:
                mg.probe_st_rdonly_group_sentinel(
                    tmp, str(link), open_fn=refuse_erofs, statvfs=st_rdonly_statvfs,
                )
            self.assertEqual(caught_link.exception.code, "STORAGE_SENTINEL_MISSING")
            nested = Path(tmp) / "sub"
            nested.mkdir()
            nested_sentinel = nested / "W"
            nested_sentinel.write_bytes(b"W")

            def nested_statvfs(path):
                if Path(str(path)).resolve() == Path(tmp).resolve():
                    return st_rdonly_statvfs()
                return rw_statvfs()

            with self.assertRaises(mg.MigrateError) as caught_nested:
                mg.probe_st_rdonly_group_sentinel(
                    tmp, str(nested_sentinel), open_fn=refuse_erofs, statvfs=nested_statvfs,
                )
            self.assertEqual(caught_nested.exception.code, "STORAGE_SILENCE_VIOLATED")
            directory = Path(tmp) / "as-dir"
            directory.mkdir()
            with self.assertRaises(mg.MigrateError) as caught_dir:
                mg.probe_st_rdonly_group_sentinel(
                    tmp, str(directory), open_fn=refuse_erofs, statvfs=st_rdonly_statvfs,
                )
            self.assertEqual(caught_dir.exception.code, "STORAGE_SENTINEL_MISSING")
            outside = Path(tmp).parent / (Path(tmp).name + "-outside-sentinel")
            outside.write_bytes(b"W")
            try:
                with self.assertRaises(mg.MigrateError) as caught_outside:
                    mg.probe_st_rdonly_group_sentinel(
                        tmp, str(outside), open_fn=refuse_erofs, statvfs=st_rdonly_statvfs,
                    )
                self.assertEqual(caught_outside.exception.code, "STORAGE_SILENCE_UNPROVEN")
            finally:
                outside.unlink()

    def test_dl119_st_rdonly_errno_less_or_timeout_is_unproven(self):
        with tempfile.TemporaryDirectory() as tmp:
            sentinel = Path(tmp) / ".mega2-frozen-sentinel"
            sentinel.write_bytes(b"W")

            def errno_less(path, flags, mode=0o600):
                raise PermissionError("EROFS: read-only file system")

            with self.assertRaises(mg.MigrateError) as caught_errno:
                mg.probe_st_rdonly_group_sentinel(
                    tmp, str(sentinel), open_fn=errno_less, statvfs=st_rdonly_statvfs,
                )
            self.assertEqual(caught_errno.exception.code, "STORAGE_SILENCE_UNPROVEN")

            def timed(path, flags, mode=0o600):
                raise TimeoutError("timeout contacting read-only replica")

            with self.assertRaises(mg.MigrateError) as caught_timeout:
                mg.probe_st_rdonly_group_sentinel(
                    tmp, str(sentinel), open_fn=timed, statvfs=st_rdonly_statvfs,
                )
            self.assertEqual(caught_timeout.exception.code, "STORAGE_SILENCE_UNPROVEN")

    def test_dl119_cross_storage_probe_report_combines_every_driver(self):
        with tempfile.TemporaryDirectory() as tmp:
            sentinel = Path(tmp) / ".mega2-frozen-sentinel"
            sentinel.write_bytes(b"W")
            report = mg.cross_storage_silence_probes(
                redis=FakeKvStore({mg.STORAGE_SENTINEL_KEY: "W"}),
                rustfs=FakeObjectStore({mg.STORAGE_SENTINEL_KEY: "W"}),
                mount_groups=[{"mount_point": tmp, "sentinel_path": str(sentinel)}],
                open_fn=refuse_erofs,
                statvfs=st_rdonly_statvfs,
            )
            self.assertEqual(sorted(report), ["redis", "rustfs", "st_rdonly"])
            self.assertEqual(report["st_rdonly"][0]["sentinel"], "W")
            self.assertEqual(report["redis"]["sentinel"], "W")
            self.assertEqual(report["rustfs"]["sentinel"], "W")

    def test_dl119_later_probe_cannot_hide_an_earlier_store_or_mount_change(self):
        redis = FakeKvStore({mg.STORAGE_SENTINEL_KEY: "W", "other": "a"})
        rustfs = FakeObjectStore(
            {mg.STORAGE_SENTINEL_KEY: "W"},
            peer=redis, peer_key="other", peer_value="b",
        )
        with self.assertRaises(mg.MigrateError) as caught_redis:
            mg.cross_storage_silence_probes(redis=redis, rustfs=rustfs)
        self.assertEqual(caught_redis.exception.code, "STORAGE_SILENCE_VIOLATED")

        with tempfile.TemporaryDirectory() as tmp_a, tempfile.TemporaryDirectory() as tmp_b:
            sentinel_a = Path(tmp_a) / ".mega2-frozen-sentinel"
            sentinel_b = Path(tmp_b) / ".mega2-frozen-sentinel"
            sentinel_a.write_bytes(b"W")
            sentinel_b.write_bytes(b"W")
            calls = {"n": 0}

            def refuse_and_mutate_first(path, flags, mode=0o600):
                calls["n"] += 1
                if calls["n"] == 2:
                    sentinel_a.write_bytes(b"X")
                raise OSError(errno.EROFS, "Read-only file system")

            with self.assertRaises(mg.MigrateError) as caught_mount:
                mg.cross_storage_silence_probes(
                    mount_groups=[
                        {"mount_point": tmp_a, "sentinel_path": str(sentinel_a)},
                        {"mount_point": tmp_b, "sentinel_path": str(sentinel_b)},
                    ],
                    open_fn=refuse_and_mutate_first,
                    statvfs=st_rdonly_statvfs,
                )
            self.assertEqual(caught_mount.exception.code, "STORAGE_SILENCE_VIOLATED")
            self.assertEqual(sentinel_a.read_bytes(), b"X")

    def test_dl119_salted_header_probe_reads_the_first_16_bytes(self):
        salt = mg.SALTED_PROBE_SALT

        def with_header(probe_salt):
            return b"Salted__" + bytes(probe_salt)[:8] + salted_body()

        def without_header(probe_salt):
            return salted_body()

        def roundtrip(ciphertext, *, salt, has_header):
            return mg.SALTED_PROBE_PLAINTEXT

        prefixed = mg.salted_header_probe(encrypt=with_header, decrypt=roundtrip)
        self.assertTrue(prefixed["has_salted_header"])
        self.assertEqual(prefixed["header"], (b"Salted__" + salt).hex())
        self.assertEqual(prefixed["ciphertext_bytes"], 32)
        self.assertEqual(prefixed["probe_plaintext_bytes"], 16)
        bare = mg.salted_header_probe(encrypt=without_header, decrypt=roundtrip)
        self.assertFalse(bare["has_salted_header"])
        self.assertEqual(bare["header"], "")
        self.assertEqual(bare["ciphertext_bytes"], 32)
        self.assertNotIn("version", prefixed)
        self.assertNotIn("openssl_version", bare)
        cipher = with_header(salt)
        raw = mg.strip_salted_header(prefixed, cipher, salt)
        self.assertEqual(len(raw), 32)
        self.assertEqual(mg.restore_salted_header(prefixed, raw, salt), cipher)
        self.assertEqual(mg.restore_salted_header(bare, cipher, salt), cipher)

    def test_dl119_salted_probe_salt_mismatch_and_truncated_output_are_refused(self):
        def wrong_salt(probe_salt):
            return b"Salted__" + b"\x00" * 8 + salted_body()

        with self.assertRaises(mg.MigrateError) as caught:
            mg.salted_header_probe(encrypt=wrong_salt)
        self.assertEqual(caught.exception.code, "SALTED_PROBE_HEADER_MISMATCH")

        def truncated_header(probe_salt):
            return b"Salted__" + bytes(probe_salt)[:8] + b"x"

        with self.assertRaises(mg.MigrateError) as caught_trunc:
            mg.salted_header_probe(encrypt=truncated_header)
        self.assertEqual(caught_trunc.exception.code, "SALTED_PROBE_FAILED")

        def short_bare(probe_salt):
            return b"x"

        with self.assertRaises(mg.MigrateError) as caught_short:
            mg.salted_header_probe(encrypt=short_bare)
        self.assertEqual(caught_short.exception.code, "SALTED_PROBE_FAILED")

        def empty(probe_salt):
            return b""

        with self.assertRaises(mg.MigrateError) as caught_empty:
            mg.salted_header_probe(encrypt=empty)
        self.assertEqual(caught_empty.exception.code, "SALTED_PROBE_FAILED")
        with self.assertRaises(mg.MigrateError) as caught_salt:
            mg.salted_header_probe(encrypt=lambda probe_salt: salted_body(), salt=b"short")
        self.assertEqual(caught_salt.exception.code, "SALTED_PROBE_SALT")
        with self.assertRaises(mg.MigrateError) as caught_restore:
            mg.restore_salted_header({"has_salted_header": True}, b"x" * 32, b"a")
        self.assertEqual(caught_restore.exception.code, "SALTED_PROBE_SALT")

    def test_dl119_salted_probe_salt_mismatch_is_refused(self):
        def wrong_salt(probe_salt):
            return b"Salted__" + b"\x00" * 8 + b"\x00" * 8

        with self.assertRaises(mg.MigrateError) as caught:
            mg.salted_header_probe(encrypt=wrong_salt)
        self.assertEqual(caught.exception.code, "SALTED_PROBE_HEADER_MISMATCH")

    def test_dl119_strip_salted_header_refuses_missing_magic_or_salt(self):
        probe = {"has_salted_header": True, "header": "", "salt": mg.SALTED_PROBE_SALT.hex()}
        with self.assertRaises(mg.MigrateError) as caught_magic:
            mg.strip_salted_header(probe, b"\x00" * 48, mg.SALTED_PROBE_SALT)
        self.assertEqual(caught_magic.exception.code, "SALTED_HEADER_MISSING")
        cipher = b"Salted__" + mg.SALTED_PROBE_SALT + salted_body()
        with self.assertRaises(mg.MigrateError) as caught_salt:
            mg.strip_salted_header(probe, cipher, None)
        self.assertEqual(caught_salt.exception.code, "SALTED_PROBE_SALT")
        with self.assertRaises(mg.MigrateError) as caught_mismatch:
            mg.strip_salted_header(probe, cipher, b"\x00" * 8)
        self.assertEqual(caught_mismatch.exception.code, "SALTED_PROBE_HEADER_MISMATCH")

    def test_dl119_salted_probe_uses_the_local_openssl_without_version_parsing(self):
        argv = mg.salted_probe_argv(mg.SALTED_PROBE_SALT.hex())
        self.assertEqual(argv[0], "openssl")
        self.assertIn("-S", argv)
        self.assertNotIn("version", argv)
        self.assertFalse(any(str(item).startswith("pass:") for item in argv))
        self.assertEqual(mg.SALTED_PROBE_PLAINTEXT, b"0123456789abcdef")
        self.assertEqual(len(mg.SALTED_PROBE_PLAINTEXT), 16)
        with mock.patch.object(mg.subprocess, "run", wraps=subprocess.run) as runner:
            probe = mg.salted_header_probe()
        # The probe measures both directions of the selected framing.
        encrypt_calls = [call for call in runner.call_args_list if "-d" not in call.args[0]]
        decrypt_calls = [call for call in runner.call_args_list if "-d" in call.args[0]]
        self.assertEqual(len(encrypt_calls), 1)
        self.assertEqual(len(decrypt_calls), 1)
        decrypt_argv = decrypt_calls[0].args[0]
        self.assertNotIn("version", decrypt_argv)
        if probe["has_salted_header"]:
            self.assertNotIn("-S", decrypt_argv)
        else:
            self.assertIn("-S", decrypt_argv)
        self.assertIn("has_salted_header", probe)
        self.assertEqual(probe["salt"], mg.SALTED_PROBE_SALT.hex())
        self.assertEqual(probe["ciphertext_bytes"], 32)
        self.assertEqual(probe["probe_plaintext_bytes"], 16)
        if probe["has_salted_header"]:
            self.assertEqual(probe["header"], (b"Salted__" + mg.SALTED_PROBE_SALT).hex())
            self.assertEqual(probe["total_bytes"], 48)
        else:
            self.assertEqual(probe["total_bytes"], 32)

    def test_dl119_cross_storage_detects_type_only_peer_mutation(self):
        redis = FakeKvStore({mg.STORAGE_SENTINEL_KEY: "W", "other": 1})
        rustfs = FakeObjectStore(
            {mg.STORAGE_SENTINEL_KEY: "W"}, peer=redis, peer_key="other", peer_value=True,
        )
        with self.assertRaises(mg.MigrateError) as caught:
            mg.cross_storage_silence_probes(redis=redis, rustfs=rustfs)
        self.assertEqual(caught.exception.code, "STORAGE_SILENCE_VIOLATED")
        self.assertIs(redis.data["other"], True)
        baseline = mg.storage_snapshot(FakeKvStore({mg.STORAGE_SENTINEL_KEY: "W", "other": 1}))
        self.assertNotEqual(mg._snapshot_digest(mg.storage_snapshot(redis)), mg._snapshot_digest(baseline))
        # ``True == 1`` in Python, so mapping equality alone cannot see this.
        self.assertEqual(mg.storage_snapshot(redis), {mg.STORAGE_SENTINEL_KEY: "W", "other": 1})

    def test_dl119_snapshot_normalizes_bytes_without_repr_collapse(self):
        binary = FakeKvStore({mg.STORAGE_SENTINEL_KEY: b"W"})
        report = mg.probe_kv_store_sentinel(binary)
        self.assertTrue(report["unchanged"])
        self.assertEqual(report["sentinel"], "W")
        self.assertEqual(mg.storage_snapshot(FakeKvStore({"a": b"x"}))["a"], "x")
        self.assertNotEqual(
            mg._snapshot_digest(mg.storage_snapshot(FakeKvStore({"a": b"x"}))),
            mg._snapshot_digest(mg.storage_snapshot(FakeKvStore({"a": "b'x'"}))),
        )
        objects = FakeObjectStore({mg.STORAGE_SENTINEL_KEY: b"W"})
        self.assertTrue(mg.probe_object_store_sentinel(objects)["unchanged"])
        with self.assertRaises(mg.MigrateError) as caught:
            mg.storage_snapshot(FakeKvStore({"a": object()}))
        self.assertEqual(caught.exception.code, "STORAGE_PROBE_UNSUPPORTED")

    def test_dl119_transport_failure_with_a_refusal_code_is_unproven(self):
        for err in (errno.EMFILE, errno.ENFILE, errno.ENETDOWN, errno.EAGAIN):
            self.assertIn(err, mg._TRANSPORT_ERRNOS)
        emfile = OSError(errno.EMFILE, "Too many open files")
        emfile.code = "READONLY"
        with self.assertRaises(mg.MigrateError) as caught_kv:
            mg.probe_kv_store_sentinel(FakeKvStore({mg.STORAGE_SENTINEL_KEY: "W"}, error=emfile))
        self.assertEqual(caught_kv.exception.code, "STORAGE_SILENCE_UNPROVEN")
        timed = TimeoutError("timeout contacting read-only replica")
        timed.code = "READONLY"
        with self.assertRaises(mg.MigrateError) as caught_timed:
            mg.probe_kv_store_sentinel(FakeKvStore({mg.STORAGE_SENTINEL_KEY: "W"}, error=timed))
        self.assertEqual(caught_timed.exception.code, "STORAGE_SILENCE_UNPROVEN")
        denied = OSError(errno.EMFILE, "Too many open files")
        denied.code = "AccessDenied"
        with self.assertRaises(mg.MigrateError) as caught_obj:
            mg.probe_object_store_sentinel(FakeObjectStore({mg.STORAGE_SENTINEL_KEY: "W"}, error=denied))
        self.assertEqual(caught_obj.exception.code, "STORAGE_SILENCE_UNPROVEN")
        with self.assertRaises(mg.MigrateError) as caught_prefix:
            mg.probe_kv_store_sentinel(
                FakeKvStore({mg.STORAGE_SENTINEL_KEY: "W"}, error=RuntimeError("READONLY_UNKNOWN"))
            )
        self.assertEqual(caught_prefix.exception.code, "STORAGE_SILENCE_UNPROVEN")
        conflicting = RuntimeError("READONLY You can't write against a read only replica")
        conflicting.code = "AccessDenied"
        with self.assertRaises(mg.MigrateError) as caught_conflict:
            mg.probe_kv_store_sentinel(FakeKvStore({mg.STORAGE_SENTINEL_KEY: "W"}, error=conflicting))
        self.assertEqual(caught_conflict.exception.code, "STORAGE_SILENCE_UNPROVEN")
        self.assertTrue(mg._kv_write_refused(RuntimeError("READONLY You can't write against a read only replica")))
        self.assertTrue(mg._object_write_refused(RuntimeError("AccessDenied object store is frozen")))
        self.assertFalse(mg._kv_write_refused(RuntimeError("READONLYISH not a refusal")))

    def test_dl119_st_rdonly_rejects_a_swapped_mount_group_binding(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "group"
            old = Path(tmp) / "old"
            root.mkdir()
            sentinel = root / ".mega2-frozen-sentinel"
            sentinel.write_bytes(b"W")

            def swap_root(path, flags, mode=0o600):
                root.rename(old)
                root.symlink_to(old, target_is_directory=True)
                raise OSError(errno.EROFS, "Read-only file system")

            with self.assertRaises(mg.MigrateError) as caught:
                mg.cross_storage_silence_probes(
                    mount_groups=[{"mount_point": str(root)}],
                    open_fn=swap_root,
                    statvfs=st_rdonly_statvfs,
                )
            self.assertIn(caught.exception.code, ("STORAGE_SILENCE_VIOLATED", "STORAGE_SILENCE_UNPROVEN"))
            self.assertTrue(root.is_symlink())
            self.assertEqual(sentinel.read_bytes(), b"W")

    def test_dl119_st_rdonly_rejects_a_rebound_mount_root_with_the_same_inode(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "group"
            old = Path(tmp) / "old"
            root.mkdir()
            sentinel = root / ".mega2-frozen-sentinel"
            sentinel.write_bytes(b"W")

            def rebound_root(path, flags, mode=0o600):
                # A different directory with the very same sentinel inode: only
                # the mount-root identity recheck can refuse this binding.
                root.rename(old)
                root.mkdir()
                os.link(str(old / ".mega2-frozen-sentinel"), str(root / ".mega2-frozen-sentinel"))
                raise OSError(errno.EROFS, "Read-only file system")

            with self.assertRaises(mg.MigrateError) as caught:
                mg.probe_st_rdonly_group_sentinel(
                    str(root), str(sentinel), open_fn=rebound_root, statvfs=st_rdonly_statvfs,
                )
            self.assertEqual(caught.exception.code, "STORAGE_SILENCE_VIOLATED")

    def test_dl119_st_rdonly_anchor_checks_dev_mount_flag_identity_and_errno(self):
        with tempfile.TemporaryDirectory() as tmp:
            sentinel = Path(tmp) / ".mega2-frozen-sentinel"
            sentinel.write_bytes(b"W")
            real_read = mg._read_regular_nofollow

            def foreign_dev(path):
                data, identity = real_read(path)
                return data, (identity[0] + 1, identity[1], identity[2])

            mg._read_regular_nofollow = foreign_dev
            try:
                with self.assertRaises(mg.MigrateError) as caught_dev:
                    mg.probe_st_rdonly_group_sentinel(
                        tmp, str(sentinel), open_fn=refuse_erofs, statvfs=st_rdonly_statvfs,
                    )
            finally:
                mg._read_regular_nofollow = real_read
            self.assertEqual(caught_dev.exception.code, "STORAGE_SILENCE_UNPROVEN")

            def root_rw(path):
                if Path(str(path)).resolve() == Path(tmp).resolve():
                    return rw_statvfs()
                return st_rdonly_statvfs()

            with self.assertRaises(mg.MigrateError) as caught_root:
                mg.probe_st_rdonly_group_sentinel(
                    tmp, str(sentinel), open_fn=refuse_erofs, statvfs=root_rw,
                )
            self.assertEqual(caught_root.exception.code, "STORAGE_SILENCE_VIOLATED")

            def replace_inode(path, flags, mode=0o600):
                replacement = Path(tmp) / "replacement"
                replacement.write_bytes(b"W")
                os.replace(str(replacement), str(sentinel))
                raise OSError(errno.EROFS, "Read-only file system")

            with self.assertRaises(mg.MigrateError) as caught_inode:
                mg.probe_st_rdonly_group_sentinel(
                    tmp, str(sentinel), open_fn=replace_inode, statvfs=st_rdonly_statvfs,
                )
            self.assertEqual(caught_inode.exception.code, "STORAGE_SILENCE_VIOLATED")

            for err in (errno.EIO, errno.ENOSPC, errno.ENOENT):
                def other_errno(path, flags, mode=0o600, err=err):
                    raise OSError(err, os.strerror(err))

                with self.assertRaises(mg.MigrateError) as caught_errno:
                    mg.probe_st_rdonly_group_sentinel(
                        tmp, str(sentinel), open_fn=other_errno, statvfs=st_rdonly_statvfs,
                    )
                self.assertEqual(caught_errno.exception.code, "STORAGE_SILENCE_UNPROVEN")

    def test_dl119_transient_peer_change_between_probes_is_violated(self):
        with tempfile.TemporaryDirectory() as tmp:
            sentinel = Path(tmp) / ".mega2-frozen-sentinel"
            sentinel.write_bytes(b"W")
            redis = FakeKvStore({mg.STORAGE_SENTINEL_KEY: "W", "other": "a"})
            rustfs = FakeObjectStore(
                {mg.STORAGE_SENTINEL_KEY: "W"}, peer=redis, peer_key="other", peer_value="b",
            )

            def restore_peer(path, flags, mode=0o600):
                # The mount probe restores the peer before the final recheck.
                redis.data["other"] = "a"
                raise OSError(errno.EROFS, "Read-only file system")

            with self.assertRaises(mg.MigrateError) as caught:
                mg.cross_storage_silence_probes(
                    redis=redis,
                    rustfs=rustfs,
                    mount_groups=[{"mount_point": tmp, "sentinel_path": str(sentinel)}],
                    open_fn=restore_peer,
                    statvfs=st_rdonly_statvfs,
                )
            self.assertEqual(caught.exception.code, "STORAGE_SILENCE_VIOLATED")
            # The recheck after the RustFS probe fired before the mount probe
            # could restore the peer: with only the final recheck the restore
            # would have hidden this mutation.
            self.assertEqual(redis.data["other"], "b")

    def test_dl119_stale_snapshot_cannot_hide_a_changed_sentinel_readback(self):
        class StaleKv(FakeKvStore):
            def __init__(self, data):
                super().__init__(data)
                self.frozen = dict(data)

            def snapshot(self):
                return dict(self.frozen)

            def get(self, key):
                return "P" if key == mg.STORAGE_SENTINEL_KEY else self.data.get(key)

        with self.assertRaises(mg.MigrateError) as caught:
            mg.probe_kv_store_sentinel(StaleKv({mg.STORAGE_SENTINEL_KEY: "W"}))
        self.assertEqual(caught.exception.code, "STORAGE_SILENCE_VIOLATED")

        class StaleObjects(FakeObjectStore):
            def get_object(self, key):
                return "P" if key == mg.STORAGE_SENTINEL_KEY else self.objects.get(key)

        with self.assertRaises(mg.MigrateError) as caught_obj:
            mg.probe_object_store_sentinel(StaleObjects({mg.STORAGE_SENTINEL_KEY: "W"}))
        self.assertEqual(caught_obj.exception.code, "STORAGE_SILENCE_VIOLATED")

    def test_dl119_salted_probe_requires_exact_plaintext_recovery(self):
        salt = mg.SALTED_PROBE_SALT
        seen = {}

        def encrypt_with_header(probe_salt):
            return b"Salted__" + bytes(probe_salt)[:8] + salted_body()

        def good_decrypt(ciphertext, *, salt, has_header):
            seen["ciphertext"] = ciphertext
            seen["has_header"] = has_header
            seen["salt"] = salt
            return mg.SALTED_PROBE_PLAINTEXT

        probe = mg.salted_header_probe(encrypt=encrypt_with_header, decrypt=good_decrypt)
        self.assertTrue(probe["has_salted_header"])
        self.assertEqual(seen["ciphertext"], b"Salted__" + salt + salted_body())
        self.assertTrue(seen["has_header"])
        self.assertEqual(seen["salt"], salt)

        def bare_encrypt(probe_salt):
            return salted_body()

        def bare_decrypt(ciphertext, *, salt, has_header):
            seen["bare"] = (ciphertext, has_header)
            return mg.SALTED_PROBE_PLAINTEXT

        bare = mg.salted_header_probe(encrypt=bare_encrypt, decrypt=bare_decrypt)
        self.assertFalse(bare["has_salted_header"])
        self.assertEqual(seen["bare"], (salted_body(), False))

        def wrong_plaintext(ciphertext, *, salt, has_header):
            return b"not-the-probe-vector"

        with self.assertRaises(mg.MigrateError) as caught:
            mg.salted_header_probe(encrypt=bare_encrypt, decrypt=wrong_plaintext)
        self.assertEqual(caught.exception.code, "SALTED_PROBE_FAILED")

        def failing_decrypt(ciphertext, *, salt, has_header):
            raise OSError("decryption failed")

        with self.assertRaises(mg.MigrateError) as caught_fail:
            mg.salted_header_probe(encrypt=bare_encrypt, decrypt=failing_decrypt)
        self.assertEqual(caught_fail.exception.code, "SALTED_PROBE_FAILED")

    def test_dl119_restore_salted_header_validates_the_salt_on_both_paths(self):
        for probe in ({"has_salted_header": False}, {"has_salted_header": True}):
            with self.assertRaises(mg.MigrateError) as caught_short:
                mg.restore_salted_header(probe, b"x" * 32, b"a")
            self.assertEqual(caught_short.exception.code, "SALTED_PROBE_SALT")
            with self.assertRaises(mg.MigrateError) as caught_int:
                mg.restore_salted_header(probe, b"x" * 32, 8)
            self.assertEqual(caught_int.exception.code, "SALTED_PROBE_SALT")
        self.assertEqual(
            mg.restore_salted_header({"has_salted_header": False}, b"x" * 32, mg.SALTED_PROBE_SALT),
            b"x" * 32,
        )
        self.assertEqual(
            mg.restore_salted_header({"has_salted_header": True}, b"x" * 32, mg.SALTED_PROBE_SALT),
            b"Salted__" + mg.SALTED_PROBE_SALT + b"x" * 32,
        )

    def test_dl119_export_cli_is_open_post_127(self):
        expectations = export_gate_expectations()
        out = io.StringIO()
        err = io.StringIO()
        code = mg.migrate_cli(["export", "--intent=drill"], out=out, err=err)
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], expectations["drill"])
        self.assertNotIn(expectations["drill_closed"], err.getvalue())
        err = io.StringIO()
        code = mg.migrate_cli(["export", "--intent=cutover"], out=out, err=err)
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], expectations["cutover"])
        self.assertEqual(out.getvalue(), "")
        with mock.patch.object(mg, "MIGRATE_DRILL_EXPORT_CLI_OPEN", False):
            err = io.StringIO()
            self.assertEqual(mg.migrate_cli(["export", "--intent=drill"], out=out, err=err), 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], expectations["drill_closed"])
        with mock.patch.object(mg, "MIGRATE_CUTOVER_EXPORT_CLI_OPEN", False):
            err = io.StringIO()
            self.assertEqual(mg.migrate_cli(["export", "--intent=cutover"], out=out, err=err), 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], expectations["cutover_closed"])
        script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        with tempfile.TemporaryDirectory() as home:
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": home, "TMPDIR": home,
                "MEGA2_DEPLOY_DIR": home, "PYTHONDONTWRITEBYTECODE": "1",
            }
            proc = subprocess.run(
                [str(script), "migrate", "export", "--intent=drill"],
                capture_output=True, text=True, check=False, env=env,
            )
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertIn(expectations["drill"], proc.stdout + proc.stderr)
            self.assertNotIn(expectations["drill_closed"], proc.stdout + proc.stderr)
            self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
