"""DL-67: `--network none` isolated export, bucket policy matrix and provenance strip."""
import contextlib
import hashlib
import io
import json
import os
import stat
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import app
from deploy_local.py import backup_restore as br


HEAD_ROOT = Path(__file__).resolve().parents[2]


def _host_mount(argv, container_path):
    prefix = ":%s:" % container_path
    for part in argv:
        if prefix in part:
            return part.split(":", 1)[0]
    raise AssertionError("missing mount for %s in %s" % (container_path, argv))


def _env_entries(argv):
    values = {}
    bare = set()
    index = 0
    while index < len(argv):
        if argv[index] == "-e" and index + 1 < len(argv):
            item = argv[index + 1]
            if "=" in item:
                key, value = item.split("=", 1)
                values[key] = value
            else:
                bare.add(item)
            index += 2
            continue
        index += 1
    return values, bare


def _independent_s3_allowed(info):
    """Oracle derived from explicit bucket capabilities, not from EXTERNAL_S3_POLICY."""
    if info.get("object_lock") is True:
        return False
    if info.get("versioned") is True and info.get("destructive_replay") is True:
        return False
    return True


def _object_listing(key, payload=None):
    body = ("BODY:" + key).encode("utf-8") if payload is None else payload
    return {"key": key, "size": len(body), "sha256": hashlib.sha256(body).hexdigest()}


def _inventory_pins():
    compose = (HEAD_ROOT / "scripts/deploy_local/py/options_schema.py").read_text(encoding="utf-8")
    bundle = (HEAD_ROOT / "deploy-local.sh").read_text(encoding="utf-8")
    return compose, bundle


def _frozen_pg(tmp, name="pgdata"):
    source = Path(tmp) / name
    (source / "base" / "1").mkdir(parents=True)
    (source / "pg_wal").mkdir()
    (source / "PG_VERSION").write_text("18\n", encoding="utf-8")
    (source / "base" / "1" / "1259").write_bytes(b"relation")
    clone = Path(tmp) / (name + "-clone")
    br.frozen_pgdata_copy(source, clone)
    return source, clone


def _frozen_rustfs(tmp, name="rustfs-live"):
    source = Path(tmp) / name
    source.mkdir()
    (source / "shard").mkdir()
    (source / "shard" / "object").write_bytes(b"rustfs-bytes")
    clone = Path(tmp) / (name + "-clone")
    br.frozen_rustfs_copy(source, clone)
    return source, clone


class StatefulPgDocker:
    def __init__(
        self,
        *,
        fail_dump=False,
        omit_dump=False,
        omit_socket=False,
        ready_without_socket=False,
        fail_rm=False,
        start_rc=0,
        start_exc=None,
        databases=None,
        users=None,
    ):
        self.calls = []
        self.fail_dump = fail_dump
        self.omit_dump = omit_dump
        self.omit_socket = omit_socket
        self.ready_without_socket = ready_without_socket
        self.fail_rm = fail_rm
        self.start_rc = start_rc
        self.start_exc = start_exc
        self.databases = set(databases or ("mega2", "project", "postgres"))
        self.users = set(users or ("postgres", "mega2"))
        self.socket_dir = None
        self.out_dir = None
        self.copy_dir = None
        self.started = False
        self.stopped = False
        self.name = None

    def run(self, *args, stdin=None, env=None):
        if len(args) == 1 and isinstance(args[0], (list, tuple)):
            args = tuple(args[0])
        argv = [str(part) for part in args]
        self.calls.append(argv)
        if argv[:2] == ["run", "-d"] and "postgres" in argv:
            if "PGDATA=%s" % br.PG_DATA_MOUNT not in argv:
                return 1, "", "PGDATA env is not aligned with the clone bind"
            if "-D" not in argv or argv[argv.index("-D") + 1] != br.PG_DATA_MOUNT:
                return 1, "", "postgres -D is not aligned with PGDATA"
            self.name = argv[argv.index("--name") + 1]
            self.copy_dir = _host_mount(argv, br.PG_DATA_MOUNT)
            self.socket_dir = _host_mount(argv, br.PG_SOCKET_MOUNT)
            self.out_dir = _host_mount(argv, br.PG_EXPORT_MOUNT)
            Path(self.socket_dir).mkdir(parents=True, exist_ok=True)
            Path(self.out_dir).mkdir(parents=True, exist_ok=True)
            self.started = True
            if self.start_exc is not None:
                raise self.start_exc
            if self.start_rc:
                return self.start_rc, "cid-created\n", "cannot start"
            if not self.omit_socket and not self.ready_without_socket:
                Path(self.socket_dir, ".s.PGSQL.5432").write_bytes(b"socket")
            return 0, "pg-iso-cid\n", ""
        if argv[:1] == ["exec"] and "pg_isready" in argv:
            if "-U" not in argv or argv[argv.index("-U") + 1] not in self.users:
                return 1, "", "unknown role"
            if self.started and (self.ready_without_socket or not self.omit_socket):
                return 0, "accepting connections\n", ""
            return 1, "", "no socket"
        if argv[:1] == ["exec"] and "pg_dump" in argv:
            if "-d" not in argv or "-U" not in argv:
                return 1, "", "pg_dump requires -d and -U"
            database = argv[argv.index("-d") + 1]
            user = argv[argv.index("-U") + 1]
            if database not in self.databases:
                return 1, "", "unknown database %s" % database
            if user not in self.users:
                return 1, "", "unknown role %s" % user
            if self.fail_dump:
                return 1, "", "dump failed"
            dump_flag = argv[argv.index("-f") + 1]
            name = Path(dump_flag).name
            if name != "%s.dump" % database:
                return 1, "", "dump file does not match -d"
            if not self.omit_dump:
                Path(self.out_dir, name).write_bytes(("PGDMP-%s-%s" % (database, user)).encode("ascii"))
            return 0, "", ""
        if argv[:2] == ["rm", "-f"]:
            if self.fail_rm:
                return 1, "", "remove failed"
            self.stopped = True
            return 0, "", ""
        return 1, "", "unexpected argv %s" % argv


class StatefulRustfsDocker:
    def __init__(
        self,
        objects,
        *,
        omit_output=False,
        fail_rm=False,
        mismatch=False,
        start_rc=0,
        start_exc=None,
        fail_ready=False,
        access_key=None,
        secret_key=None,
        bucket=None,
    ):
        self.calls = []
        self.stdins = []
        self.envs = []
        self.objects = {item["key"]: item for item in objects}
        self.omit_output = omit_output
        self.fail_rm = fail_rm
        self.mismatch = mismatch
        self.start_rc = start_rc
        self.start_exc = start_exc
        self.fail_ready = fail_ready
        self.access_key = access_key or br.RUSTFS_ACCESS_KEY_DEFAULT
        self.secret_key = secret_key or br.RUSTFS_SECRET_KEY_DEFAULT
        self.bucket = bucket or br.RUSTFS_BUCKET
        self.out_dir = None
        self.copy_dir = None
        self.started = False
        self.stopped = False
        self.isolated_id = "rustfs-iso-cid"
        self.name = None

    def answer(self, query):
        """The JSON documents of `rustfs/rc:v0.1.38`, recorded from the real client."""
        if query == "rc-list":
            items = []
            for key, item in self.objects.items():
                body = b"" if item["size"] == 0 else ("BODY:" + key).encode("utf-8")
                items.append({
                    "key": key, "size_bytes": item["size"],
                    "etag": item["etag"] if "etag" in item else hashlib.md5(body).hexdigest(),
                    "storage_class": "STANDARD", "is_dir": False,
                })
            return {"items": items, "truncated": self.truncated}
        if query == "rc-versioning":
            return {"bucket": self.bucket, "enabled": self.versioned or None,
                    "status": "Enabled" if self.versioned else "Not configured"}
        if query == "rc-lock":
            return {"type": "locks", "data": {"items": [{"bucket": self.bucket, "object_lock_enabled": self.locked}]}}
        return {"items": list(self.versions), "truncated": False}

    truncated = False
    versioned = False
    locked = False
    versions = ()

    def run(self, *args, stdin=None, env=None):
        if len(args) == 1 and isinstance(args[0], (list, tuple)):
            args = tuple(args[0])
        argv = [str(part) for part in args]
        self.calls.append(argv)
        self.stdins.append(stdin)
        self.envs.append(env)
        values, bare = _env_entries(argv)
        if argv[:2] == ["run", "-d"] and "--network" in argv and argv[argv.index("--network") + 1] == "none":
            image = argv[-1]
            if "@sha256:" not in image or image.startswith("mega2-rustfs"):
                return 1, "", "unpinned rustfs server image %s" % image
            if values.get("RUSTFS_ACCESS_KEY") != self.access_key:
                return 1, "", "server access key mismatch"
            if "RUSTFS_SECRET_KEY" not in bare or "RUSTFS_SECRET_KEY" in values:
                return 1, "", "server secret must not appear in argv"
            if not env or env.get("RUSTFS_SECRET_KEY") != self.secret_key:
                return 1, "", "server secret was not supplied on the env channel"
            if values.get("RUSTFS_VOLUMES") != br.RUSTFS_DATA_MOUNT:
                return 1, "", "RUSTFS_VOLUMES must be /data"
            if values.get("RUSTFS_UNSAFE_BYPASS_DISK_CHECK") != "true":
                return 1, "", "missing RUSTFS_UNSAFE_BYPASS_DISK_CHECK"
            mount = [part for part in argv if part.endswith(":%s:rw" % br.RUSTFS_DATA_MOUNT)]
            if not mount:
                return 1, "", "rustfs clone is not mounted writable at /data"
            self.name = argv[argv.index("--name") + 1]
            self.copy_dir = mount[0].split(":", 1)[0]
            self.started = True
            if self.start_exc is not None:
                raise self.start_exc
            if self.start_rc:
                return self.start_rc, "cid-created\n", "cannot start"
            return 0, self.isolated_id + "\n", ""
        if argv[:1] == ["exec"] and "curl" in argv:
            if self.started and not self.fail_ready:
                return 0, "ok\n", ""
            return 1, "", "not ready"
        if "-i" in argv and "-c" in argv:
            if self.omit_output:
                return 0, "", ""
            image = None
            for part in argv:
                if part.startswith("rustfs/rc:"):
                    image = part
            if image is None or "@sha256:" not in image:
                return 1, "", "unpinned rustfs client image"
            if "--network" not in argv or not argv[argv.index("--network") + 1].startswith("container:"):
                return 1, "", "client must share the isolated container network"
            if values.get("RUSTFS_ACCESS_KEY") != self.access_key:
                return 1, "", "client access key mismatch"
            if values.get("RUSTFS_ENDPOINT") != br.RUSTFS_ENDPOINT:
                return 1, "", "client endpoint mismatch"
            if "RUSTFS_SECRET_KEY" in values or any("RUSTFS_SECRET_KEY=" in part for part in argv):
                return 1, "", "client secret must not appear in argv"
            if stdin != self.secret_key + "\n":
                return 1, "", "client secret must arrive on stdin"
            query = argv[-1]
            if query in ("rc-list", "rc-versions", "rc-versioning", "rc-lock"):
                script = argv[argv.index("-c") + 1]
                if '"isolated/%s"' % self.bucket not in script:
                    return 3, "", "Bucket not found"
                return 0, json.dumps(self.answer(query)), ""
            key = values.get("RUSTFS_OBJECT_KEY")
            if not key:
                return 1, "", "missing RUSTFS_OBJECT_KEY"
            script = argv[argv.index("-c") + 1]
            if "/usr/bin/rc alias set" not in script or "/usr/bin/rc cp --" not in script:
                return 1, "", "client must set an alias and copy with rc"
            if 'isolated/%s/$RUSTFS_OBJECT_KEY' % self.bucket not in script:
                return 1, "", "client must copy the env key from the requested bucket"
            if "/export/objects/$1" not in script:
                return 1, "", "client must write the opaque id from shell $1"
            if any(part.startswith("--key=") for part in argv):
                return 1, "", "dead --key channel must not be used"
            positionals = argv[argv.index("-c") + 2 :]
            if len(positionals) != 2 or positionals[0] != "rc-get":
                return 1, "", "client shell positionals must be rc-get and the opaque id"
            oid = positionals[1]
            if not oid.startswith("o"):
                return 1, "", "opaque id must be shell $1"
            host_out = _host_mount(argv, "/export")
            objects_dir = Path(host_out) / "objects"
            objects_dir.mkdir(parents=True, exist_ok=True)
            listed = self.objects.get(key)
            if listed is None:
                return 1, "", "unknown object key %s" % key
            if self.mismatch:
                payload = b"MISMATCH"
            elif listed["size"] == 0:
                payload = b""
            else:
                payload = ("BODY:" + key).encode("utf-8")
            (objects_dir / oid).write_bytes(payload)
            return 0, "", ""
        if argv[:2] == ["rm", "-f"]:
            if self.fail_rm:
                return 1, "", "remove failed"
            self.stopped = True
            return 0, "", ""
        return 1, "", "unexpected argv %s" % argv


class IsolatedExportTests(unittest.TestCase):
    def test_dl67_frozen_pgdata_copy_is_a_private_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "pgdata"
            (source / "base" / "1").mkdir(parents=True)
            (source / "pg_wal").mkdir()
            (source / "pg_xact").mkdir()
            (source / "PG_VERSION").write_text("16\n", encoding="utf-8")
            (source / "base" / "1" / "1259").write_bytes(b"\x00" * 64)
            destination = Path(tmp) / "isolated"
            destination.mkdir()
            os.chmod(destination, 0o755)
            record = br.frozen_pgdata_copy(source, destination)
            self.assertEqual(record["root_mode"], 0o700)
            self.assertEqual(stat.S_IMODE(os.stat(destination).st_mode), 0o700)
            paths = sorted(entry["path"] for entry in record["files"])
            self.assertEqual(paths, ["PG_VERSION", "base/1/1259"])
            self.assertIn("pg_wal", record["directories"])
            self.assertIn("pg_xact", record["directories"])
            self.assertTrue((destination / "pg_wal").is_dir())
            self.assertTrue((destination / "pg_xact").is_dir())
            self.assertEqual(stat.S_IMODE(os.stat(destination / "pg_wal").st_mode), 0o700)
            for entry in record["files"]:
                self.assertEqual(entry["mode"], 0o600)
                self.assertEqual(stat.S_IMODE(os.stat(destination / entry["path"]).st_mode), 0o600)
            self.assertFalse(source.is_symlink())
            self.assertEqual((source / "PG_VERSION").read_text(encoding="utf-8"), "16\n")
            self.assertEqual((destination / "PG_VERSION").read_text(encoding="utf-8"), "16\n")

    def test_dl67_frozen_pgdata_copy_refuses_tablespace_and_wal_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "pgdata"
            (source / "base").mkdir(parents=True)
            (source / "PG_VERSION").write_text("16\n", encoding="utf-8")
            (source / "pg_tblspc").mkdir()
            (source / "pg_tblspc" / "16384").symlink_to("/nonexistent-tblspc")
            with self.assertRaises(br.BackupError) as raised:
                br.frozen_pgdata_copy(source, Path(tmp) / "isolated-tblspc")
            self.assertEqual(raised.exception.code, "PGDATA_SYMLINK")
            self.assertFalse((Path(tmp) / "isolated-tblspc" / "pg_tblspc" / "16384").exists())

            wal_source = Path(tmp) / "pgdata-wal"
            wal_source.mkdir()
            (wal_source / "PG_VERSION").write_text("16\n", encoding="utf-8")
            (wal_source / "pg_wal").symlink_to("/nonexistent-wal")
            with self.assertRaises(br.BackupError) as wal_raised:
                br.frozen_pgdata_copy(wal_source, Path(tmp) / "isolated-wal")
            self.assertEqual(wal_raised.exception.code, "PGDATA_SYMLINK")
            self.assertFalse((Path(tmp) / "isolated-wal" / "pg_wal").exists())

    def test_dl67_frozen_copy_aborts_when_scandir_cannot_read_a_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "pg"
            nested = source / "base" / "1"
            nested.mkdir(parents=True)
            (source / "PG_VERSION").write_text("18\n", encoding="utf-8")
            (nested / "1259").write_bytes(b"relation")
            real_scandir = os.scandir

            def guarded(path):
                if Path(path).name == "1":
                    raise PermissionError("injected scandir failure")
                return real_scandir(path)

            destination = Path(tmp) / "copy"
            with mock.patch("os.scandir", side_effect=guarded):
                with self.assertRaises(PermissionError):
                    br.frozen_pgdata_copy(source, destination)
            self.assertFalse((destination / "base" / "1" / "1259").exists())
            self.assertEqual((nested / "1259").read_bytes(), b"relation")
            self.assertEqual((source / "PG_VERSION").read_text(encoding="utf-8"), "18\n")
            rustfs = Path(tmp) / "rustfs"
            hidden = rustfs / "shard"
            hidden.mkdir(parents=True)
            (hidden / "object").write_bytes(b"secret")

            def guarded_rustfs(path):
                if Path(path).name == "shard":
                    raise PermissionError("injected rustfs scandir failure")
                return real_scandir(path)

            rustfs_dest = Path(tmp) / "rustfs-copy"
            with mock.patch("os.scandir", side_effect=guarded_rustfs):
                with self.assertRaises(PermissionError):
                    br.frozen_rustfs_copy(rustfs, rustfs_dest)
            self.assertFalse((rustfs_dest / "shard" / "object").exists())
            self.assertEqual((hidden / "object").read_bytes(), b"secret")
            self.assertTrue(rustfs.is_dir())

    def test_dl67_frozen_pgdata_copy_refuses_overlap_nonempty_and_any_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "pgdata"
            source.mkdir()
            os.chmod(source, 0o750)
            (source / "PG_VERSION").write_text("16\n", encoding="utf-8")
            before_mode = stat.S_IMODE(os.stat(source).st_mode)
            before_bytes = (source / "PG_VERSION").read_bytes()
            with self.assertRaises(br.BackupError) as same:
                br.frozen_pgdata_copy(source, source)
            self.assertEqual(same.exception.code, "PGDATA_COPY_OVERLAP")
            self.assertEqual(stat.S_IMODE(os.stat(source).st_mode), before_mode)
            self.assertEqual((source / "PG_VERSION").read_bytes(), before_bytes)

            nested = source / "clone"
            with self.assertRaises(br.BackupError) as inside:
                br.frozen_pgdata_copy(source, nested)
            self.assertEqual(inside.exception.code, "PGDATA_COPY_OVERLAP")
            self.assertFalse(nested.exists())
            self.assertEqual(stat.S_IMODE(os.stat(source).st_mode), before_mode)

            stale = Path(tmp) / "stale"
            stale.mkdir()
            (stale / "junk").write_text("old\n", encoding="utf-8")
            with self.assertRaises(br.BackupError) as nonempty:
                br.frozen_pgdata_copy(source, stale)
            self.assertEqual(nonempty.exception.code, "PGDATA_DEST_NOT_EMPTY")
            self.assertEqual((stale / "junk").read_text(encoding="utf-8"), "old\n")
            self.assertEqual((source / "PG_VERSION").read_bytes(), before_bytes)

            linked = Path(tmp) / "pgdata-link"
            (linked / "global").mkdir(parents=True)
            (linked / "PG_VERSION").write_text("16\n", encoding="utf-8")
            (linked / "base").symlink_to("/nonexistent-base")
            with self.assertRaises(br.BackupError) as base_link:
                br.frozen_pgdata_copy(linked, Path(tmp) / "isolated-base")
            self.assertEqual(base_link.exception.code, "PGDATA_SYMLINK")
            control = Path(tmp) / "pgdata-control"
            (control / "global").mkdir(parents=True)
            (control / "PG_VERSION").write_text("16\n", encoding="utf-8")
            (control / "global" / "pg_control").symlink_to("/nonexistent-control")
            with self.assertRaises(br.BackupError) as control_link:
                br.frozen_pgdata_copy(control, Path(tmp) / "isolated-control")
            self.assertEqual(control_link.exception.code, "PGDATA_SYMLINK")

            live = Path(tmp) / "pgdata-live"
            live.mkdir()
            (live / "PG_VERSION").write_text("16\n", encoding="utf-8")
            (live / "postmaster.pid").write_text("1\n", encoding="utf-8")
            with self.assertRaises(br.BackupError) as frozen:
                br.frozen_pgdata_copy(live, Path(tmp) / "isolated-live")
            self.assertEqual(frozen.exception.code, "PGDATA_NOT_FROZEN")
            self.assertFalse((Path(tmp) / "isolated-live").exists())

    def test_dl67_frozen_rustfs_copy_is_private_and_exporters_refuse_live_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            live, clone = _frozen_rustfs(tmp)
            self.assertEqual(stat.S_IMODE(os.stat(clone).st_mode), 0o700)
            self.assertEqual((clone / "shard" / "object").read_bytes(), b"rustfs-bytes")
            self.assertEqual(stat.S_IMODE(os.stat(clone / "shard" / "object").st_mode), 0o600)
            ownership = br.frozen_rustfs_copy(live, Path(tmp) / "rustfs-clone-2")["ownership"]
            if os.geteuid() == 0:
                self.assertEqual(ownership["owner"], "10001:10001")
                self.assertEqual(ownership["uid"], 10001)
            else:
                self.assertEqual(ownership["owner"], "installer")
                self.assertEqual(ownership["uid"], os.getuid())
            linked = Path(tmp) / "rustfs-link"
            linked.mkdir()
            (linked / "alias").symlink_to(live / "shard" / "object")
            with self.assertRaises(br.BackupError) as sym:
                br.frozen_rustfs_copy(linked, Path(tmp) / "rustfs-link-clone")
            self.assertEqual(sym.exception.code, "RUSTFS_SYMLINK")
            wide = Path(tmp) / "live-data"
            wide.mkdir()
            os.chmod(wide, 0o755)
            (wide / "object").write_bytes(b"live")
            docker = StatefulRustfsDocker([_object_listing("k")])
            with self.assertRaises(br.BackupError) as live_dir:
                br.isolated_rustfs_export(docker, "rustfs-cid", str(wide), str(Path(tmp) / "out-live"), [_object_listing("k")])
            self.assertEqual(live_dir.exception.code, "CLONE_NOT_FROZEN")
            self.assertFalse(docker.started)
            pg_live = Path(tmp) / "pg-live"
            pg_live.mkdir()
            os.chmod(pg_live, 0o755)
            pg_docker = StatefulPgDocker()
            with self.assertRaises(br.BackupError) as pg_refused:
                br.isolated_pg_export(
                    pg_docker, br.PG18_IMAGE, str(pg_live), str(Path(tmp) / "sock"), str(Path(tmp) / "pg-out"), ["mega2"]
                )
            self.assertEqual(pg_refused.exception.code, "CLONE_NOT_FROZEN")
            self.assertFalse(pg_docker.started)
            source, pg_clone = _frozen_pg(tmp, "pg-ok")
            overlap = StatefulPgDocker()
            with self.assertRaises(br.BackupError) as overlapped:
                br.isolated_pg_export(
                    overlap,
                    br.PG18_IMAGE,
                    str(pg_clone),
                    str(Path(tmp) / "sock-overlap"),
                    str(Path(tmp) / "pg-out-overlap"),
                    ["mega2"],
                    live_dir=pg_clone,
                )
            self.assertEqual(overlapped.exception.code, "CLONE_LIVE_OVERLAP")
            self.assertFalse(overlap.started)
            rustfs_overlap = StatefulRustfsDocker([_object_listing("k")])
            with self.assertRaises(br.BackupError) as rustfs_live:
                br.isolated_rustfs_export(
                    rustfs_overlap,
                    "rustfs-cid",
                    str(clone),
                    str(Path(tmp) / "out-overlap"),
                    [_object_listing("k")],
                    live_dir=clone,
                )
            self.assertEqual(rustfs_live.exception.code, "CLONE_LIVE_OVERLAP")
            self.assertTrue(source.is_dir())

    def test_dl67_pg_server_argv_aligns_pg18_pgdata(self):
        argv = br.pg_server_argv(br.PG18_IMAGE, "/clone", "/sock", "/out", "iso")
        self.assertIn("PGDATA=%s" % br.PG_DATA_MOUNT, argv)
        self.assertIn("/clone:%s:rw" % br.PG_DATA_MOUNT, argv)
        self.assertEqual(argv[argv.index("-D") + 1], br.PG_DATA_MOUNT)
        self.assertEqual(argv[argv.index("-e") + 1], "PGDATA=%s" % br.PG_DATA_MOUNT)
        self.assertIn(br.PG18_IMAGE, argv)
        compose, bundle = _inventory_pins()
        self.assertIn(br.PG18_IMAGE, compose)
        self.assertIn(br.PG18_IMAGE, bundle)

    def test_dl67_pg_export_starts_isolated_server_before_dumping_every_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, copy_dir = _frozen_pg(tmp)
            docker = StatefulPgDocker()
            record = br.isolated_pg_export(
                docker,
                br.PG18_IMAGE,
                str(copy_dir),
                str(Path(tmp) / "socket"),
                str(Path(tmp) / "out"),
                ["mega2", "project"],
                user="mega2",
                live_dir=source,
            )
            self.assertEqual(record["network"], "none")
            self.assertTrue(record["writable"])
            self.assertEqual(record["copy"], str(copy_dir))
            self.assertEqual(record["user"], "mega2")
            self.assertEqual([item["database"] for item in record["dumps"]], ["mega2", "project"])
            self.assertTrue(docker.started)
            self.assertTrue(docker.stopped)
            start = docker.calls[0]
            self.assertEqual(start[:2], ["run", "-d"])
            self.assertEqual(start[start.index("--network") + 1], "none")
            self.assertIn("listen_addresses=", start)
            self.assertIn("unix_socket_directories=%s" % br.PG_SOCKET_MOUNT, " ".join(start))
            self.assertIn("%s:%s:rw" % (copy_dir, br.PG_DATA_MOUNT), start)
            self.assertIn("PGDATA=%s" % br.PG_DATA_MOUNT, start)
            self.assertNotIn("-p", start)
            self.assertNotIn("--publish", start)
            self.assertTrue(start[start.index("--name") + 1].startswith("mega2-backup-pg-"))
            self.assertNotEqual(start[start.index("--name") + 1], "mega2-backup-pg-%d" % os.getpid())
            dump_calls = [argv for argv in docker.calls if "pg_dump" in argv]
            self.assertEqual(len(dump_calls), 2)
            ready_index = next(i for i, argv in enumerate(docker.calls) if "pg_isready" in argv)
            dump_index = next(i for i, argv in enumerate(docker.calls) if "pg_dump" in argv)
            self.assertLess(0, ready_index)
            self.assertLess(ready_index, dump_index)
            for argv, database in zip(dump_calls, ("mega2", "project")):
                self.assertEqual(argv[0], "exec")
                self.assertIn("-Fc", argv)
                self.assertIn(br.PG_SOCKET_MOUNT, argv)
                self.assertEqual(argv[argv.index("-d") + 1], database)
                self.assertEqual(argv[argv.index("-U") + 1], "mega2")
                self.assertTrue(argv[argv.index("-f") + 1].endswith(".dump"))
            for database in ("mega2", "project"):
                dump_path = Path(record["out"]) / ("%s.dump" % database)
                self.assertEqual(dump_path.read_bytes(), ("PGDMP-%s-mega2" % database).encode("ascii"))
            self.assertEqual(docker.calls[-1][:2], ["rm", "-f"])
            self.assertEqual(docker.calls[-1][2], record["name"])
            unknown = StatefulPgDocker()
            with self.assertRaises(br.BackupError) as bad_db:
                br.isolated_pg_export(
                    unknown, br.PG18_IMAGE, str(copy_dir), str(Path(tmp) / "socket-bad"),
                    str(Path(tmp) / "out-bad"), ["missing"], user="mega2",
                )
            self.assertEqual(bad_db.exception.code, "PG_EXPORT_FAILED")
            bad_user = StatefulPgDocker()
            with mock.patch.object(br.time, "sleep", return_value=None):
                with self.assertRaises(br.BackupError) as role:
                    br.isolated_pg_export(
                        bad_user, br.PG18_IMAGE, str(copy_dir), str(Path(tmp) / "socket-role"),
                        str(Path(tmp) / "out-role"), ["mega2"], user="nobody",
                    )
            self.assertEqual(role.exception.code, "PG_SOCKET_NOT_READY")
            self.assertTrue(bad_user.stopped)

    def test_dl67_pg_export_cleans_up_server_when_dump_fails_or_output_is_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            _source, copy_dir = _frozen_pg(tmp)
            failing = StatefulPgDocker(fail_dump=True)
            with self.assertRaises(br.BackupError) as failed:
                br.isolated_pg_export(
                    failing, br.PG18_IMAGE, str(copy_dir), str(Path(tmp) / "socket-fail"),
                    str(Path(tmp) / "out-fail"), ["mega2"], user="mega2",
                )
            self.assertEqual(failed.exception.code, "PG_EXPORT_FAILED")
            self.assertTrue(failing.started)
            self.assertTrue(failing.stopped)
            self.assertEqual(failing.calls[-1][:2], ["rm", "-f"])

            missing = StatefulPgDocker(omit_dump=True)
            with self.assertRaises(br.BackupError) as absent:
                br.isolated_pg_export(
                    missing, br.PG18_IMAGE, str(copy_dir), str(Path(tmp) / "socket-miss"),
                    str(Path(tmp) / "out-miss"), ["mega2"], user="mega2",
                )
            self.assertEqual(absent.exception.code, "PG_EXPORT_MISSING")
            self.assertTrue(missing.stopped)

    def test_dl67_pg_export_refuses_empty_databases_stale_output_and_unready_socket(self):
        with tempfile.TemporaryDirectory() as tmp:
            _source, copy_dir = _frozen_pg(tmp)
            docker = StatefulPgDocker()
            with self.assertRaises(br.BackupError) as empty:
                br.isolated_pg_export(
                    docker, br.PG18_IMAGE, str(copy_dir), str(Path(tmp) / "socket-empty"),
                    str(Path(tmp) / "out-empty"), [],
                )
            self.assertEqual(empty.exception.code, "PG_DATABASES_EMPTY")
            self.assertFalse(docker.started)

            first = StatefulPgDocker()
            out = Path(tmp) / "reuse-out"
            record = br.isolated_pg_export(
                first, br.PG18_IMAGE, str(copy_dir), str(Path(tmp) / "socket-reuse"), str(out), ["mega2"], user="mega2",
            )
            stale = Path(record["dumps"][0]["dump"])
            self.assertTrue(stale.is_file())
            second = StatefulPgDocker(omit_dump=True)
            with self.assertRaises(br.BackupError) as reused:
                br.isolated_pg_export(
                    second, br.PG18_IMAGE, str(copy_dir), str(Path(tmp) / "socket-reuse-2"), str(out), ["mega2"], user="mega2",
                )
            self.assertEqual(reused.exception.code, "PG_EXPORT_MISSING")
            self.assertTrue(stale.is_file())

            no_socket = StatefulPgDocker(omit_socket=True)
            with mock.patch.object(br.time, "sleep", return_value=None):
                with self.assertRaises(br.BackupError) as unreadiness:
                    br.isolated_pg_export(
                        no_socket, br.PG18_IMAGE, str(copy_dir), str(Path(tmp) / "socket-none"),
                        str(Path(tmp) / "out-none"), ["mega2"], user="mega2",
                    )
            self.assertEqual(unreadiness.exception.code, "PG_SOCKET_NOT_READY")
            self.assertTrue(no_socket.stopped)
            self.assertEqual(sum(1 for argv in no_socket.calls if "pg_isready" in argv), br.READY_ATTEMPTS)

            ready_only = StatefulPgDocker(ready_without_socket=True)
            with mock.patch.object(br.time, "sleep", return_value=None):
                with self.assertRaises(br.BackupError) as missing_file:
                    br.isolated_pg_export(
                        ready_only, br.PG18_IMAGE, str(copy_dir), str(Path(tmp) / "socket-file"),
                        str(Path(tmp) / "out-file"), ["mega2"], user="mega2",
                    )
            self.assertEqual(missing_file.exception.code, "PG_SOCKET_NOT_READY")
            self.assertFalse((Path(tmp) / "socket-file" / ".s.PGSQL.5432").exists())

            teardown = StatefulPgDocker(fail_rm=True)
            with self.assertRaises(br.BackupError) as cleanup:
                br.isolated_pg_export(
                    teardown, br.PG18_IMAGE, str(copy_dir), str(Path(tmp) / "socket-rm"),
                    str(Path(tmp) / "out-rm"), ["mega2"], user="mega2",
                )
            self.assertEqual(cleanup.exception.code, "EXPORT_TEARDOWN_FAILED")
            self.assertIn(teardown.name, cleanup.exception.message)

            masked = StatefulPgDocker(fail_dump=True, fail_rm=True)
            with self.assertRaises(br.BackupError) as primary:
                br.isolated_pg_export(
                    masked, br.PG18_IMAGE, str(copy_dir), str(Path(tmp) / "socket-mask"),
                    str(Path(tmp) / "out-mask"), ["mega2"], user="mega2",
                )
            self.assertEqual(primary.exception.code, "PG_EXPORT_FAILED")
            self.assertFalse(primary.exception.cleanup["ok"])
            self.assertEqual(primary.exception.cleanup["container"], masked.name)
            self.assertIn("remove failed", primary.exception.message)

    def test_dl67_failed_container_start_still_removes_the_named_container(self):
        with tempfile.TemporaryDirectory() as tmp:
            _source, copy_dir = _frozen_pg(tmp)
            failed = StatefulPgDocker(start_rc=125)
            with self.assertRaises(br.BackupError) as pg_start:
                br.isolated_pg_export(
                    failed, br.PG18_IMAGE, str(copy_dir), str(Path(tmp) / "socket-125"),
                    str(Path(tmp) / "out-125"), ["mega2"], user="mega2",
                )
            self.assertEqual(pg_start.exception.code, "PG_SERVER_FAILED")
            self.assertTrue(failed.started)
            self.assertTrue(failed.stopped)
            self.assertEqual(failed.calls[-1], ["rm", "-f", failed.name])

            exploded = StatefulPgDocker(start_exc=RuntimeError("engine exploded"))
            with self.assertRaises(RuntimeError):
                br.isolated_pg_export(
                    exploded, br.PG18_IMAGE, str(copy_dir), str(Path(tmp) / "socket-exc"),
                    str(Path(tmp) / "out-exc"), ["mega2"], user="mega2",
                )
            self.assertTrue(exploded.stopped)
            self.assertEqual(exploded.calls[-1][:2], ["rm", "-f"])

            _live, rustfs_clone = _frozen_rustfs(tmp)
            objects = [_object_listing("only")]
            rustfs_failed = StatefulRustfsDocker(objects, start_rc=125)
            with self.assertRaises(br.BackupError) as rustfs_start:
                br.isolated_rustfs_export(
                    rustfs_failed, "rustfs-cid", str(rustfs_clone), str(Path(tmp) / "rustfs-125"), objects,
                )
            self.assertEqual(rustfs_start.exception.code, "RUSTFS_EXPORT_FAILED")
            self.assertTrue(rustfs_failed.stopped)
            self.assertEqual(rustfs_failed.calls[-1], ["rm", "-f", rustfs_failed.name])

            rustfs_exc = StatefulRustfsDocker(objects, start_exc=RuntimeError("rustfs exploded"))
            with self.assertRaises(RuntimeError):
                br.isolated_rustfs_export(
                    rustfs_exc, "rustfs-cid", str(rustfs_clone), str(Path(tmp) / "rustfs-exc"), objects,
                )
            self.assertTrue(rustfs_exc.stopped)
            self.assertEqual(rustfs_exc.calls[-1][:2], ["rm", "-f"])
            self.assertNotEqual(failed.name, rustfs_failed.name)

    def test_dl67_rustfs_copy_shares_the_container_network_and_keeps_case_distinct_keys(self):
        objects = [
            _object_listing("Bucket/A"),
            _object_listing("bucket/a"),
            _object_listing("bucket/B"),
            _object_listing("-dash-key"),
        ]
        docker = StatefulRustfsDocker(objects, access_key="backup-ak", secret_key="backup-sk", bucket="mega2")
        with tempfile.TemporaryDirectory() as tmp:
            live, clone = _frozen_rustfs(tmp)
            out = Path(tmp) / "out"
            record = br.isolated_rustfs_export(
                docker,
                "rustfs-cid",
                str(clone),
                str(out),
                objects,
                access_key="backup-ak",
                secret_key="backup-sk",
                bucket="mega2",
                live_dir=live,
            )
            start = docker.calls[0]
            self.assertEqual(start[:2], ["run", "-d"])
            self.assertEqual(start[start.index("--network") + 1], "none")
            self.assertIn(br.RUSTFS_SERVER_IMAGE, start)
            self.assertIn("%s:%s:rw" % (clone, br.RUSTFS_DATA_MOUNT), start)
            values, bare = _env_entries(start)
            self.assertEqual(values["RUSTFS_ACCESS_KEY"], "backup-ak")
            self.assertIn("RUSTFS_SECRET_KEY", bare)
            self.assertEqual(values["RUSTFS_VOLUMES"], "/data")
            self.assertEqual(values["RUSTFS_UNSAFE_BYPASS_DISK_CHECK"], "true")
            self.assertNotIn("backup-sk", " ".join(start))
            get_calls = [argv for argv in docker.calls if "-i" in argv and "-c" in argv]
            self.assertEqual(len(get_calls), 4)
            ready_index = next(i for i, argv in enumerate(docker.calls) if "curl" in argv)
            get_index = next(i for i, argv in enumerate(docker.calls) if "-i" in argv and "-c" in argv)
            self.assertLess(ready_index, get_index)
            seen_keys = []
            for argv, stdin in zip(docker.calls, docker.stdins):
                if "-i" not in argv or "-c" not in argv:
                    continue
                self.assertEqual(argv[argv.index("--network") + 1], "container:%s" % record["isolated_container"])
                self.assertNotIn("--publish", argv)
                self.assertIn(br.RUSTFS_CLIENT_IMAGE, argv)
                env, _bare = _env_entries(argv)
                self.assertEqual(env["RUSTFS_ENDPOINT"], br.RUSTFS_ENDPOINT)
                self.assertEqual(env["RUSTFS_ACCESS_KEY"], "backup-ak")
                self.assertEqual(stdin, "backup-sk\n")
                self.assertNotIn("backup-sk", " ".join(argv))
                self.assertFalse(any(part.startswith("--key=") for part in argv))
                self.assertIn("/export/objects/$1", argv[argv.index("-c") + 1])
                self.assertIn('isolated/mega2/$RUSTFS_OBJECT_KEY', argv[argv.index("-c") + 1])
                self.assertTrue(argv[argv.index("-c") + 3].startswith("o"))
                seen_keys.append(env["RUSTFS_OBJECT_KEY"])
            self.assertEqual(sorted(seen_keys), ["-dash-key", "Bucket/A", "bucket/B", "bucket/a"])
            index = record["index"]
            self.assertEqual(sorted(index), ["o000001", "o000002", "o000003", "o000004"])
            self.assertEqual(
                [index[key]["key"] for key in sorted(index)],
                ["-dash-key", "Bucket/A", "bucket/B", "bucket/a"],
            )
            bodies = {}
            for oid, entry in index.items():
                payload = (Path(record["out"]) / "objects" / oid).read_bytes()
                bodies[entry["key"]] = payload
                self.assertEqual(entry["size"], len(payload))
                self.assertEqual(entry["sha256"], hashlib.sha256(payload).hexdigest())
            self.assertEqual(bodies["Bucket/A"], b"BODY:Bucket/A")
            self.assertEqual(bodies["bucket/a"], b"BODY:bucket/a")
            self.assertEqual(bodies["-dash-key"], b"BODY:-dash-key")
            self.assertNotEqual(bodies["Bucket/A"], bodies["bucket/a"])
            written = json.loads((Path(record["out"]) / "rustfs-index.json").read_text(encoding="utf-8"))
            self.assertEqual(written, index)
            self.assertEqual(br.opaque_object_index(objects)["o000001"]["key"], "-dash-key")
            archive = Path(tmp) / "rustfs.tar.gz"
            packed = br.write_archive(archive, record["members"])
            names = [item["name"] for item in packed["members"]]
            self.assertEqual(
                names,
                ["objects/o000001", "objects/o000002", "objects/o000003", "objects/o000004", "rustfs-index.json"],
            )
            with tarfile.open(archive, "r:gz") as tar:
                archived = json.loads(tar.extractfile("rustfs-index.json").read().decode("utf-8"))
                self.assertEqual(archived["o000002"]["key"], "Bucket/A")
                self.assertEqual(tar.extractfile("objects/o000002").read(), b"BODY:Bucket/A")
                self.assertEqual(tar.extractfile("objects/o000004").read(), b"BODY:bucket/a")
            self.assertTrue(docker.stopped)
            compose, bundle = _inventory_pins()
            self.assertIn(br.RUSTFS_SERVER_IMAGE, compose)
            self.assertIn(br.RUSTFS_CLIENT_IMAGE, compose)
            self.assertIn(br.RUSTFS_SERVER_IMAGE, bundle)
            self.assertIn(br.RUSTFS_CLIENT_IMAGE, bundle)
            with self.assertRaises(br.BackupError) as unpinned:
                br.require_digest_pinned_image("rustfs/rustfs:latest", role="rustfs server")
            self.assertEqual(unpinned.exception.code, "IMAGE_NOT_PINNED")
            with self.assertRaises(br.BackupError) as short:
                br.isolated_rustfs_export(
                    StatefulRustfsDocker(objects),
                    "rustfs-cid",
                    str(clone),
                    str(Path(tmp) / "out-unpinned"),
                    objects,
                    image="mega2-rustfs",
                )
            self.assertEqual(short.exception.code, "IMAGE_NOT_PINNED")

    def test_dl67_rustfs_duplicate_keys_missing_size_and_missing_output_are_refused(self):
        with self.assertRaises(br.BackupError) as dup:
            br.opaque_object_index([{"key": "a"}, {"key": "a"}])
        self.assertEqual(dup.exception.code, "RUSTFS_DUPLICATE_KEY")
        empty_digest = hashlib.sha256(b"").hexdigest()
        with self.assertRaises(br.BackupError) as omitted:
            br.opaque_object_index([{"key": "empty", "sha256": empty_digest}])
        self.assertEqual(omitted.exception.code, "RUSTFS_LISTING_INCOMPLETE")
        zero = br.opaque_object_index([{"key": "empty", "size": 0, "sha256": empty_digest}])
        self.assertEqual(zero["o000001"]["size"], 0)
        with self.assertRaises(br.BackupError) as boolean:
            br.opaque_object_index([{"key": "empty", "size": False, "sha256": empty_digest}])
        self.assertEqual(boolean.exception.code, "RUSTFS_LISTING_INCOMPLETE")
        with self.assertRaises(br.BackupError) as fractional:
            br.opaque_object_index([{"key": "empty", "size": 1.5, "sha256": empty_digest}])
        self.assertEqual(fractional.exception.code, "RUSTFS_LISTING_INCOMPLETE")

        objects = [_object_listing("only")]
        docker = StatefulRustfsDocker(objects, omit_output=True)
        with tempfile.TemporaryDirectory() as tmp:
            _live, clone = _frozen_rustfs(tmp)
            with self.assertRaises(br.BackupError) as missing:
                br.isolated_rustfs_export(docker, "rustfs-cid", str(clone), str(Path(tmp) / "out"), objects)
            self.assertEqual(missing.exception.code, "RUSTFS_EXPORT_MISSING")
            self.assertTrue(docker.stopped)

            first = StatefulRustfsDocker([_object_listing("A")])
            out = Path(tmp) / "reuse"
            record = br.isolated_rustfs_export(first, "rustfs-cid", str(clone), str(out), [_object_listing("A")])
            stale = Path(record["out"]) / "objects" / "o000001"
            self.assertEqual(stale.read_bytes(), b"BODY:A")
            second = StatefulRustfsDocker([_object_listing("B")], omit_output=True)
            with self.assertRaises(br.BackupError) as relabel:
                br.isolated_rustfs_export(second, "rustfs-cid", str(clone), str(out), [_object_listing("B")])
            self.assertEqual(relabel.exception.code, "RUSTFS_EXPORT_MISSING")
            self.assertEqual(stale.read_bytes(), b"BODY:A")

            mismatch = StatefulRustfsDocker(objects, mismatch=True)
            with self.assertRaises(br.BackupError) as digest:
                br.isolated_rustfs_export(mismatch, "rustfs-cid", str(clone), str(Path(tmp) / "out-mismatch"), objects)
            self.assertEqual(digest.exception.code, "RUSTFS_EXPORT_MISMATCH")

            incomplete = StatefulRustfsDocker(objects)
            with self.assertRaises(br.BackupError) as listing:
                br.isolated_rustfs_export(
                    incomplete, "rustfs-cid", str(clone), str(Path(tmp) / "out-listing"),
                    [{"key": "only", "size": 4}],
                )
            self.assertEqual(listing.exception.code, "RUSTFS_LISTING_INCOMPLETE")

            zero_objects = [_object_listing("zero", payload=b"")]
            zero_docker = StatefulRustfsDocker(zero_objects)
            zero_record = br.isolated_rustfs_export(
                zero_docker, "rustfs-cid", str(clone), str(Path(tmp) / "out-zero"), zero_objects,
            )
            self.assertEqual(zero_record["index"]["o000001"]["size"], 0)
            self.assertEqual((Path(zero_record["out"]) / "objects" / "o000001").read_bytes(), b"")

            surplus_root = Path(record["out"])
            (surplus_root / "objects" / "surplus").write_bytes(b"old")
            members = br.rustfs_export_members(surplus_root, record["index"])
            self.assertEqual([item["name"] for item in members], ["objects/o000001", "rustfs-index.json"])

            teardown = StatefulRustfsDocker(objects, fail_rm=True)
            with self.assertRaises(br.BackupError) as cleanup:
                br.isolated_rustfs_export(teardown, "rustfs-cid", str(clone), str(Path(tmp) / "out-rm"), objects)
            self.assertEqual(cleanup.exception.code, "EXPORT_TEARDOWN_FAILED")
            self.assertIn(teardown.name, cleanup.exception.message)

            masked = StatefulRustfsDocker(objects, omit_output=True, fail_rm=True)
            with self.assertRaises(br.BackupError) as primary:
                br.isolated_rustfs_export(masked, "rustfs-cid", str(clone), str(Path(tmp) / "out-mask"), objects)
            self.assertEqual(primary.exception.code, "RUSTFS_EXPORT_MISSING")
            self.assertFalse(primary.exception.cleanup["ok"])
            self.assertEqual(primary.exception.cleanup["container"], masked.name)

            unreadiness = StatefulRustfsDocker(objects, fail_ready=True)
            with mock.patch.object(br.time, "sleep", return_value=None):
                with self.assertRaises(br.BackupError) as ready:
                    br.isolated_rustfs_export(
                        unreadiness, "rustfs-cid", str(clone), str(Path(tmp) / "out-ready"), objects,
                    )
            self.assertEqual(ready.exception.code, "RUSTFS_NOT_READY")
            self.assertEqual(sum(1 for argv in unreadiness.calls if "curl" in argv), br.READY_ATTEMPTS)
            self.assertTrue(unreadiness.stopped)

    def test_dl67_external_s3_bucket_matrix_has_zero_deviations(self):
        buckets = [
            {"versioned": False, "object_lock": False},
            {"versioned": True, "object_lock": False, "destructive_replay": False},
            {"versioned": False, "object_lock": True},
            {"versioned": True, "object_lock": False, "destructive_replay": True},
            {"versioned": True, "object_lock": True},
            {"versioned": True, "object_lock": True, "destructive_replay": True},
        ]
        matrix = br.external_s3_matrix(buckets)
        required = [_independent_s3_allowed(info) for info in buckets]
        self.assertEqual(required, [True, True, False, False, False, False])
        self.assertEqual([row["allowed"] for row in matrix["rows"]], required)
        self.assertEqual(
            [row["shape"] for row in matrix["rows"]],
            [
                "unversioned_unlocked",
                "versioned_nondestructive",
                "object_lock",
                "versioned_destructive",
                "object_lock",
                "object_lock",
            ],
        )
        self.assertEqual([matrix["rows"][index]["allowed"] for index in (0, 3, 2)], [True, False, False])
        self.assertIsNone(matrix["rows"][0]["code"])
        self.assertEqual(matrix["rows"][2]["code"], "EXTERNAL_S3_OBJECT_LOCK")
        self.assertEqual(matrix["rows"][3]["code"], "EXTERNAL_S3_DESTRUCTIVE_REPLAY")
        self.assertEqual(matrix["rows"][4]["code"], "EXTERNAL_S3_OBJECT_LOCK")
        self.assertEqual(matrix["rows"][5]["code"], "EXTERNAL_S3_OBJECT_LOCK")
        independent_deviations = sum(
            1 for row, info in zip(matrix["rows"], buckets) if row["allowed"] != _independent_s3_allowed(info)
        )
        self.assertEqual(independent_deviations, 0)
        self.assertEqual(matrix["deviations"], independent_deviations)
        blocked_unversioned = sum(
            1 for row, info in zip(matrix["rows"], buckets)
            if (not info.get("versioned") and not info.get("object_lock") and not row["allowed"])
        )
        allowed_destructive = sum(
            1 for row, info in zip(matrix["rows"], buckets)
            if (info.get("versioned") and info.get("destructive_replay") and row["allowed"])
        )
        allowed_lock = sum(1 for row, info in zip(matrix["rows"], buckets) if (info.get("object_lock") and row["allowed"]))
        self.assertEqual(blocked_unversioned + allowed_destructive + allowed_lock, 0)

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "s3-out"
            out.mkdir()
            allowed = br.require_external_s3_export(buckets[0], output_dir=out)
            self.assertTrue(allowed["allowed"])
            self.assertEqual(list(out.iterdir()), [])
            missing = Path(tmp) / "s3-missing"
            with self.assertRaises(br.BackupError) as locked:
                br.require_external_s3_export(buckets[4], output_dir=missing)
            self.assertEqual(locked.exception.code, "EXTERNAL_S3_OBJECT_LOCK")
            self.assertFalse(missing.exists())
            with self.assertRaises(br.BackupError) as destructive:
                br.require_external_s3_export(buckets[3], output_dir=out)
            self.assertEqual(destructive.exception.code, "EXTERNAL_S3_DESTRUCTIVE_REPLAY")
            self.assertEqual(list(out.iterdir()), [])
            with self.assertRaises(br.BackupError) as unknown:
                br.require_external_s3_export({}, output_dir=out)
            self.assertEqual(unknown.exception.code, "EXTERNAL_S3_UNKNOWN_SHAPE")
            with self.assertRaises(br.BackupError) as partial:
                br.require_external_s3_export({"versioned": True}, output_dir=out)
            self.assertEqual(partial.exception.code, "EXTERNAL_S3_UNKNOWN_SHAPE")
            with self.assertRaises(br.BackupError) as missing_replay:
                br.require_external_s3_export({"versioned": True, "object_lock": False}, output_dir=out)
            self.assertEqual(missing_replay.exception.code, "EXTERNAL_S3_UNKNOWN_SHAPE")
            self.assertEqual(list(out.iterdir()), [])
            self.assertFalse(missing.exists())

        original = dict(br.EXTERNAL_S3_POLICY)
        try:
            br.EXTERNAL_S3_POLICY["object_lock"] = (True, None)
            drifted = br.external_s3_matrix([{"versioned": True, "object_lock": True}])
            self.assertGreater(drifted["deviations"], 0)
            self.assertTrue(drifted["rows"][0]["allowed"])
            self.assertFalse(_independent_s3_allowed({"versioned": True, "object_lock": True}))
        finally:
            br.EXTERNAL_S3_POLICY.clear()
            br.EXTERNAL_S3_POLICY.update(original)

    def test_dl67_provenance_area_is_isolated_and_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            authority = Path(tmp) / ".mega2-authority.json"
            authority.write_text(json.dumps({"project": "mega2", "generation": 3}), encoding="utf-8")
            os.chmod(authority, 0o600)
            destination = Path(tmp) / "backup.tar.gz"
            record = br.write_archive(destination, [br.provenance_member(authority)], extra={"tx_id": "tx-prov"})
            self.assertEqual(stat.S_IMODE(os.stat(destination).st_mode), 0o600)
            members = record["members"]
            self.assertEqual([item["name"] for item in members], ["provenance/.mega2-authority.json"])
            self.assertEqual(members[0]["classification"], "provenance-only")
            self.assertEqual(members[0]["mode"], 0o400)
            self.assertNotIn(".mega2-authority.json", [item["name"] for item in members])
            with tarfile.open(destination, "r:gz") as archive:
                names = archive.getnames()
                self.assertEqual(names, ["manifest.json", "provenance/.mega2-authority.json"])
                provenance = archive.getmember("provenance/.mega2-authority.json")
                self.assertEqual(stat.S_IMODE(provenance.mode), 0o400)
                index = json.loads(archive.extractfile("manifest.json").read().decode("utf-8"))
                self.assertEqual(index["bundle_kind"], "backup")
                self.assertEqual(index["extra"], {"tx_id": "tx-prov"})
                self.assertEqual(index["members"][0]["classification"], "provenance-only")

            forced = Path(tmp) / "forced.tar.gz"
            forced_record = br.write_archive(
                forced,
                [{
                    "name": "provenance/.mega2-authority.json",
                    "path": str(authority),
                    "mode": 0o644,
                    "classification": "payload",
                }],
            )
            self.assertEqual(forced_record["members"][0]["mode"], 0o400)
            self.assertEqual(forced_record["members"][0]["classification"], "provenance-only")

            with self.assertRaises(br.BackupError) as classified:
                br.write_archive(
                    Path(tmp) / "classified.tar.gz",
                    [{"name": "x", "data": b"x", "classification": br.PROVENANCE_ONLY}],
                    require_provenance=True,
                )
            self.assertEqual(classified.exception.code, "AUTHORITY_OUTSIDE_PROVENANCE")
            self.assertFalse((Path(tmp) / "classified.tar.gz").exists())

            with self.assertRaises(br.BackupError) as absent:
                br.write_archive(
                    Path(tmp) / "absent.tar.gz",
                    [{"name": "x", "data": b"x"}],
                    require_provenance=True,
                )
            self.assertEqual(absent.exception.code, "AUTHORITY_OUTSIDE_PROVENANCE")

    def test_dl67_mixed_payload_strips_authority_and_rejects_traversal_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            payload = Path(tmp) / "payload"
            payload.mkdir()
            (payload / "config.json").write_text("{}\n", encoding="utf-8")
            authority = payload / ".mega2-authority.json"
            authority.write_text(json.dumps({"project": "mega2", "generation": 3}), encoding="utf-8")
            listed = br.directory_members(payload, "data")
            self.assertEqual([item["name"] for item in listed], ["data/.mega2-authority.json", "data/config.json"])
            with self.assertRaises(br.BackupError) as dropped:
                br.write_archive(Path(tmp) / "dropped.tar.gz", listed)
            self.assertEqual(dropped.exception.code, "AUTHORITY_OUTSIDE_PROVENANCE")
            self.assertFalse((Path(tmp) / "dropped.tar.gz").exists())

            mixed = listed + [br.provenance_member(authority)]
            destination = Path(tmp) / "mixed.tar.gz"
            record = br.write_archive(destination, mixed, require_provenance=True)
            names = [item["name"] for item in record["members"]]
            self.assertEqual(names, ["data/config.json", "provenance/.mega2-authority.json"])
            self.assertNotIn("data/.mega2-authority.json", names)
            self.assertEqual(record["members"][1]["mode"], 0o400)
            self.assertEqual(record["members"][1]["classification"], "provenance-only")
            with tarfile.open(destination, "r:gz") as archive:
                self.assertEqual(
                    archive.getnames(),
                    ["manifest.json", "data/config.json", "provenance/.mega2-authority.json"],
                )

            other = Path(tmp) / "other-authority.json"
            other.write_text(json.dumps({"project": "mega2", "generation": 2}), encoding="utf-8")
            with self.assertRaises(br.BackupError) as mismatch:
                br.write_archive(
                    Path(tmp) / "mismatch.tar.gz",
                    [
                        {"name": "data/.mega2-authority.json", "data": authority.read_bytes()},
                        {"name": "provenance/.mega2-authority.json", "path": str(other)},
                    ],
                    require_provenance=True,
                )
            self.assertEqual(mismatch.exception.code, "AUTHORITY_CONTENT_MISMATCH")
            self.assertFalse((Path(tmp) / "mismatch.tar.gz").exists())

            linked_root = Path(tmp) / "linked-payload"
            linked_root.mkdir()
            (linked_root / "config.json").write_text("{}\n", encoding="utf-8")
            (linked_root / "alias").symlink_to(linked_root / "config.json")
            with self.assertRaises(br.BackupError) as linked:
                br.directory_members(linked_root, "data")
            self.assertEqual(linked.exception.code, "ARCHIVE_SYMLINK")

            with self.assertRaises(br.BackupError) as multi:
                br.write_archive(
                    Path(tmp) / "multi.tar.gz",
                    [br.provenance_member(authority), br.provenance_member(authority)],
                )
            self.assertEqual(multi.exception.code, "AUTHORITY_OUTSIDE_PROVENANCE")

            with self.assertRaises(br.BackupError) as reserved:
                br.write_archive(Path(tmp) / "reserved.tar.gz", [{"name": "manifest.json", "data": b"{}"}])
            self.assertEqual(reserved.exception.code, "ARCHIVE_MEMBER_NAME")
            with self.assertRaises(br.BackupError) as duplicate:
                br.write_archive(
                    Path(tmp) / "dup.tar.gz",
                    [{"name": "x", "data": b"a"}, {"name": "x", "data": b"b"}],
                )
            self.assertEqual(duplicate.exception.code, "ARCHIVE_MEMBER_NAME")

            for bad in ("../escape", "/abs", "", "foo/../bar", "nul\0name", "foo//bar"):
                with self.assertRaises(br.BackupError) as raised:
                    br.write_archive(Path(tmp) / "bad.tar.gz", [{"name": bad, "data": b"x", "mode": 0o600}])
                self.assertEqual(raised.exception.code, "ARCHIVE_MEMBER_NAME")
            self.assertFalse((Path(tmp) / "bad.tar.gz").exists())
            self.assertFalse((Path(tmp) / "escape").exists())

    def test_dl67_archive_publication_is_atomic_private_and_iterator_safe(self):
        with tempfile.TemporaryDirectory() as tmp:
            authority = Path(tmp) / ".mega2-authority.json"
            authority.write_text(json.dumps({"project": "mega2"}), encoding="utf-8")
            destination = Path(tmp) / "backup.tar.gz"
            previous = os.umask(0o022)
            try:
                first = br.write_archive(destination, iter([br.provenance_member(authority)]))
            finally:
                os.umask(previous)
            self.assertEqual(stat.S_IMODE(os.stat(destination).st_mode), 0o600)
            self.assertEqual(first["mode"], 0o600)
            self.assertEqual(first["sha256"], hashlib.sha256(destination.read_bytes()).hexdigest())
            self.assertEqual(first["size"], destination.stat().st_size)
            self.assertTrue(destination.read_bytes().startswith(b"\x1f\x8b"))
            with tarfile.open(destination, "r:gz") as archive:
                self.assertEqual(archive.getnames(), ["manifest.json", "provenance/.mega2-authority.json"])

            opened = []
            real_open = os.open

            def tracking_open(path, flags, mode=0o777, *args, **kwargs):
                handle = real_open(path, flags, mode, *args, **kwargs)
                if str(path).endswith(".partial"):
                    opened.append((str(path), stat.S_IMODE(os.fstat(handle).st_mode), flags))
                return handle

            with mock.patch("os.open", side_effect=tracking_open):
                br.write_archive(destination, [br.provenance_member(authority)])
            prior = destination.read_bytes()
            self.assertTrue(opened)
            staged_path, staged_mode, staged_flags = opened[0]
            self.assertEqual(staged_mode, 0o600)
            self.assertTrue(staged_flags & os.O_CREAT)
            self.assertTrue(staged_flags & os.O_EXCL)
            self.assertTrue(staged_flags & os.O_NOFOLLOW)
            self.assertEqual(stat.S_IMODE(os.stat(destination).st_mode), 0o600)

            def boom(*args, **kwargs):
                raise OSError("injected archive failure")

            with mock.patch.object(tarfile.TarFile, "addfile", side_effect=boom):
                with self.assertRaises(OSError):
                    br.write_archive(destination, [br.provenance_member(authority)])
            self.assertEqual(destination.read_bytes(), prior)
            self.assertEqual(stat.S_IMODE(os.stat(destination).st_mode), 0o600)
            leftovers = [path.name for path in Path(tmp).iterdir() if path.name.endswith(".partial")]
            self.assertEqual(leftovers, [])

            victim = Path(tmp) / "victim.txt"
            victim.write_text("keep-me\n", encoding="utf-8")
            link = Path(tmp) / "linked.tar.gz"
            link.symlink_to(victim)
            with self.assertRaises(br.BackupError) as linked:
                br.write_archive(link, [br.provenance_member(authority)])
            self.assertEqual(linked.exception.code, "ARCHIVE_SYMLINK")
            self.assertEqual(victim.read_text(encoding="utf-8"), "keep-me\n")
            self.assertTrue(link.is_symlink())

            published = {}
            real_replace = os.replace

            def racing_replace(src, dst):
                real_replace(src, dst)
                if Path(dst) != raced:
                    return
                published["staging"] = Path(dst).read_bytes()
                Path(dst).write_bytes(b"OTHER-PUBLICATION")

            raced = Path(tmp) / "raced.tar.gz"
            with mock.patch("os.replace", side_effect=racing_replace):
                raced_record = br.write_archive(raced, [{"name": "A", "data": b"A"}])
            self.assertEqual(raced_record["sha256"], hashlib.sha256(published["staging"]).hexdigest())
            self.assertEqual(raced_record["size"], len(published["staging"]))
            self.assertNotEqual(raced_record["sha256"], hashlib.sha256(b"OTHER-PUBLICATION").hexdigest())
            self.assertEqual(raced.read_bytes(), b"OTHER-PUBLICATION")
            self.assertEqual(raced_record["members"][0]["name"], "A")


class BackupCliGateTests(unittest.TestCase):
    def test_dl67_backup_entry_is_open(self):
        self.assertIs(br.BACKUP_CLI_OPEN, True)
        self.assertIsNone(br.gate_refusal_code("backup"))
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = br.main(["/nonexistent"])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "BACKUP_DRIVERS_REQUIRED")

        app_err = io.StringIO()
        app_out = io.StringIO()
        rc = app.cli_main(["backup"], stdout=app_out, stderr=app_err)
        self.assertEqual(rc, 2)
        self.assertEqual(json.loads(app_err.getvalue())["error"]["code"], "BACKUP_DRIVERS_REQUIRED")

    def test_dl67_backup_verify_entry_is_open(self):
        self.assertIs(br.BACKUP_VERIFY_CLI_OPEN, True)
        self.assertIsNone(br.gate_refusal_code("backup verify"))
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = br.main(["verify", "/nonexistent.tar.gz"])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "BACKUP_ARCHIVE_MISSING")

        app_err = io.StringIO()
        app_out = io.StringIO()
        rc = app.cli_main(["backup", "verify", "/nonexistent.tar.gz"], stdout=app_out, stderr=app_err)
        self.assertEqual(rc, 2)
        self.assertEqual(json.loads(app_err.getvalue())["error"]["code"], "BACKUP_ARCHIVE_MISSING")


class S3ListingTests(unittest.TestCase):
    """DL-67: objects come from the S3 API, never from the data directory."""

    def export(self, docker, tmp):
        source = Path(tmp) / "copy"
        source.mkdir(mode=0o700)
        # RustFS keeps metadata files on disk; none of them is an object key.
        (source / "mega2").mkdir()
        (source / "mega2" / "xl.meta").write_bytes(b"internal")
        br.isolated_rustfs_export(docker, None, source, Path(tmp) / "out", None)
        index = next(Path(tmp, "out").rglob("rustfs-index.json"))
        return json.loads(index.read_text(encoding="utf-8")), index.parent

    def test_dl67_logical_case_distinct_keys_are_exported(self):
        keys = ["Dir/Obj", "dir/obj", "sp ace/\u00e9.bin"]
        docker = StatefulRustfsDocker([
            {"key": key, "size": len(("BODY:" + key).encode("utf-8"))} for key in keys
        ])
        with tempfile.TemporaryDirectory() as tmp:
            index, root = self.export(docker, tmp)
            self.assertEqual([index[oid]["key"] for oid in sorted(index)], sorted(keys))
            for oid, item in index.items():
                body = (root / "objects" / oid).read_bytes()
                self.assertEqual(body, ("BODY:" + item["key"]).encode("utf-8"))
                self.assertEqual(item["sha256"], hashlib.sha256(body).hexdigest())
        listing = [argv for argv in docker.calls if argv[-1] == "rc-list"]
        self.assertEqual(len(listing), 1)
        self.assertEqual(listing[0][listing[0].index("--network") + 1], "container:" + docker.isolated_id)
        self.assertFalse(any(docker.secret_key in part for part in listing[0]))

    def test_dl67_truncated_failed_or_unverifiable_listings_are_refused(self):
        def etag(value):
            return lambda docker: docker.objects["a"].update(etag=value)

        cases = [
            (lambda docker: setattr(docker, "truncated", True), "RUSTFS_LISTING_INCOMPLETE"),
            (lambda docker: setattr(docker, "bucket", "elsewhere"), "RUSTFS_LISTING_FAILED"),
            (lambda docker: setattr(docker, "mismatch", True), "RUSTFS_EXPORT_MISMATCH"),
            (etag("0" * 32), "RUSTFS_EXPORT_MISMATCH"),
            (etag(None), "RUSTFS_LISTING_INCOMPLETE"),
        ]
        for prepare, code in cases:
            docker = StatefulRustfsDocker([{"key": "a", "size": len(b"BODY:a")}])
            prepare(docker)
            with self.subTest(code=code), tempfile.TemporaryDirectory() as tmp:
                with self.assertRaises(br.BackupError) as caught:
                    self.export(docker, tmp)
                self.assertEqual(caught.exception.code, code)
                self.assertTrue(docker.stopped)

    def test_dl67_object_client_has_a_home_its_user_can_write(self):
        # `rc alias set` writes under HOME, and --user replaces the image's user.
        argv = br.rustfs_get_argv("cid", "a", "o" * 64, "/out")
        image = argv.index(br.RUSTFS_CLIENT_IMAGE)
        self.assertIn("--user", argv[:image])
        self.assertEqual(
            [argv[i + 1] for i in range(image) if argv[i] == "-e" and argv[i + 1].startswith("HOME=")], ["HOME=/tmp"],
        )

    def test_dl67_external_capabilities_are_measured(self):
        docker = StatefulRustfsDocker([])
        target = {"network": "container:x"}
        self.assertEqual(br.probe_external_s3(docker, **target), {"versioned": False, "object_lock": False})
        docker.versioned = True
        docker.versions = [{"key": "a", "is_latest": True, "is_delete_marker": False}]
        self.assertEqual(
            br.probe_external_s3(docker, **target),
            {"versioned": True, "object_lock": False, "destructive_replay": False},
        )
        for entry in ({"is_latest": False, "is_delete_marker": False}, {"is_latest": True, "is_delete_marker": True}):
            docker.versions = [entry]
            self.assertTrue(br.probe_external_s3(docker, **target)["destructive_replay"])
        docker.locked = None
        with self.assertRaises(br.BackupError) as caught:
            br.probe_external_s3(docker, **target)
        self.assertEqual(caught.exception.code, "EXTERNAL_S3_UNKNOWN_SHAPE")

    def test_dl67_external_configuration_is_complete_or_refused(self):
        env = {"MEGA_BACKUP_S3_ENDPOINT": "https://s3.invalid", "MEGA_BACKUP_S3_BUCKET": "b-1",
               "MEGA_BACKUP_S3_ACCESS_KEY": "ak", "MEGA_BACKUP_S3_SECRET_KEY": "sk"}
        with mock.patch.dict(os.environ, env):
            target = br.external_s3_target(br.site_drivers()["external_s3"])
            self.assertEqual((target["endpoint"], target["bucket"], target["network"]), ("https://s3.invalid", "b-1", "bridge"))
            del os.environ["MEGA_BACKUP_S3_SECRET_KEY"]
            with self.assertRaises(br.BackupError) as caught:
                br.external_s3_target(br.site_drivers()["external_s3"])
            self.assertEqual(caught.exception.code, "EXTERNAL_S3_INCOMPLETE")
        with self.assertRaises(br.BackupError) as caught:
            br.rustfs_query(StatefulRustfsDocker([]), "list", bucket='x"; rm -rf /', network="none")
        self.assertEqual(caught.exception.code, "RUSTFS_BUCKET_INVALID")
