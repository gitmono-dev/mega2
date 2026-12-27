"""DL-46: streaming `backup verify`, ARCHIVE_INTEGRITY_ONLY and trial restore."""
import contextlib
import errno
import gzip
import hashlib
import io
import json
import os
import re
import resource
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import tracemalloc
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import backup_restore as br
from deploy_local.py import test_readonly


def _argv_labels(argv):
    labels = {}
    index = 0
    while index < len(argv):
        part = argv[index]
        if part == "--label" and index + 1 < len(argv):
            key, _, value = argv[index + 1].partition("=")
            labels[key] = value
            index += 2
            continue
        if part.startswith("--label="):
            key, _, value = part[len("--label="):].partition("=")
            labels[key] = value
        index += 1
    return labels


def _positional_name(argv):
    skip_value = False
    name = None
    for part in argv:
        if skip_value:
            skip_value = False
            continue
        if part in ("--label", "--name", "-v", "--network", "--entrypoint"):
            skip_value = True
            continue
        if part.startswith("-"):
            continue
        name = part
    return name


class FakeDocker:
    """Stands in for the trial stack; records every argv and stored Vault value."""

    def __init__(self, run_rc=0, probe_rc=0, probe_out=None, cleanup_rc=0):
        self.calls = []
        self.run_rc = run_rc
        self.probe_rc = probe_rc
        self.probe_out = probe_out
        self.cleanup_rc = cleanup_rc
        self.volumes = set()
        self.containers = set()
        self.vault = {}
        self.volume_info = {}
        self.volume_payload = {}
        self.container_info = {}
        self.container_ids = {}
        self.container_volume = {}
        self._seq = 0

    def _resolve_container(self, key):
        if key in self.container_ids:
            return self.container_ids[key]
        if key in self.containers:
            return key
        return None

    def _container_document(self, name):
        meta = self.container_info.get(name) or {"id": name, "labels": {}}
        volume = self.container_volume.get(name)
        mounts = []
        if volume:
            mounts.append({"Type": "volume", "Name": volume, "Source": volume, "Destination": br.PG_DATA_MOUNT})
        return {
            "Id": meta["id"],
            "Name": "/" + name,
            "Image": PG_IMAGE,
            "RestartCount": 0,
            "Config": {"Image": "mega2-trial-image", "Labels": dict(meta["labels"])},
            "HostConfig": {"RestartPolicy": {"Name": "no"}},
            "State": {"Status": "running", "Running": True, "ExitCode": 0, "StartedAt": "2026-01-01T00:00:00Z"},
            "Labels": dict(meta["labels"]),
            "Mounts": mounts,
        }

    def _postgres(self, argv, payload):
        """A server that knows only the databases created and loaded into it."""
        index = 2 if argv[1] == "-i" else 1
        name = self._resolve_container(argv[index])
        if name is None:
            return 1, "", "absent"
        databases = self.volume_payload[self.container_volume[name]]
        command = argv[index + 1:]
        if command[0] == "pg_isready":
            return 0, "accepting connections", ""
        if command[0] == "createdb":
            databases[command[-1]] = ""
            return 0, "", ""
        database = command[command.index("-d") + 1]
        if payload is not None:
            databases[database] += payload.read().decode("utf-8")
            return 0, "", ""
        sql = command[-1]
        if sql == "SELECT datname FROM pg_catalog.pg_database":
            return 0, "".join(item + "\n" for item in ["postgres"] + sorted(databases)), ""
        if sql == br.TRIAL_CONTENT_SQL:
            return 0, "%d\n" % databases[database].count("CREATE "), ""
        if sql == br.VAULT_LOCATE_SQL:
            return 0, "public\n" if "CREATE TABLE public.vault" in databases[database] else "", ""
        if sql == br.VAULT_STATE_SQL % "public":
            if self.probe_out is not None or self.probe_rc:
                return self.probe_rc, self.probe_out or "", ""
            return 0, vault_digest(databases[database]) + "\n", ""
        return 1, "", "unexpected SQL %s" % sql

    def run(self, argv, input=None):
        argv = [str(part) for part in argv]
        self.calls.append(argv)
        if argv[:2] == ["volume", "inspect"]:
            name = argv[-1]
            if name not in self.volumes:
                return (1, "", "Error: No such volume: %s" % name)
            labels = self.volume_info.get(name, {})
            return (0, json.dumps([{"Name": name, "Labels": labels}]), "")
        if argv[:2] == ["volume", "create"]:
            name = _positional_name(argv[2:])
            labels = _argv_labels(argv[2:])
            self.volumes.add(name)
            self.volume_info[name] = labels
            return 0, name, ""
        if argv[:2] == ["volume", "rm"]:
            if self.cleanup_rc != 0:
                return self.cleanup_rc, "", "busy"
            name = argv[-1]
            self.volumes.discard(name)
            self.volume_info.pop(name, None)
            self.volume_payload.pop(name, None)
            return 0, "", ""
        if argv[0] == "ps":
            names = sorted(self.containers)
            body = "\n".join(names)
            if body:
                body += "\n"
            return 0, body, ""
        if argv[0] == "inspect":
            key = argv[-1]
            name = self._resolve_container(key)
            if name is None:
                return (1, "", "Error: No such container: %s" % key)
            return (0, json.dumps([self._container_document(name)]), "")
        if argv[0] == "run":
            name = argv[argv.index("--name") + 1] if "--name" in argv else "unnamed"
            labels = _argv_labels(argv)
            mount = argv[argv.index("-v") + 1] if "-v" in argv else ""
            volume = mount.split(":", 1)[0] if mount else None
            self._seq += 1
            cid = "cid-%d" % self._seq
            self.containers.add(name)
            self.container_info[name] = {"id": cid, "labels": labels}
            self.container_ids[cid] = name
            if volume:
                self.container_volume[name] = volume
            if argv[-1] != PG_IMAGE or argv[argv.index("--pull") + 1] != "never":
                return 125, "", "the trial must run the pinned image without pulling"
            if self.run_rc != 0:
                return self.run_rc, "", "start failed"
            self.volume_payload[volume] = {}
            return 0, cid, ""
        if argv[0] == "exec":
            return self._postgres(argv, input)
        if argv[0] == "rm":
            if self.cleanup_rc != 0:
                return self.cleanup_rc, "", "busy"
            key = argv[-1]
            name = self.container_ids.pop(key, None)
            if name is None and key in self.containers:
                name = key
            if name is not None:
                meta = self.container_info.pop(name, None)
                if meta:
                    self.container_ids.pop(meta.get("id"), None)
                self.containers.discard(name)
                self.vault.pop(name, None)
            return 0, "", ""
        return 1, "", "unsupported command: %s" % argv[0]


def plant_anchor(path, *, index_sha=None):
    """Write a bounded sidecar. `index_sha` defaults to a placeholder digest."""
    archive_sha = hashlib.sha256(Path(path).read_bytes()).hexdigest()
    if index_sha is None:
        index_sha = "ab" * 32
    body = json.dumps({
        "schema": br.ARCHIVE_ANCHOR_SCHEMA,
        "archive_sha256": archive_sha,
        "index_sha256": index_sha,
    }, indent=2, sort_keys=True) + "\n"
    br.write_private_file(br.archive_anchor_path(path), body)


def build_archive(path, payloads=("alpha", "bravo"), *, marker="vault-readable", identity="unbound"):
    members = [{"name": "payload/data/%d.txt" % index, "data": text, "mode": 0o600} for index, text in enumerate(payloads)]
    if marker is not None:
        members.append({"name": br.VAULT_MARKER_MEMBER, "data": marker, "mode": 0o600})
    if identity == "unbound":
        identity = identity_document(False)
    if identity is not None:
        members.append({"name": br.PG_IDENTITY_FILE, "data": json.dumps(identity), "mode": 0o600})
    return br.write_archive(path, members, extra={"tx_id": "tx-verify"})


PG_IMAGE = "sha256:" + "9e" * 32
VAULT_ROWS = (("core/keyring", b"\x00\xff"), ("sys/token", b"abc"))
CORE_KEY = json.dumps({"secret_shares": ["share"], "root_token": "token"})


def vault_dump(rows=VAULT_ROWS):
    """A plain dump whose Vault rows are readable by `vault_digest`."""
    lines = ["-- PostgreSQL database dump", "CREATE TABLE public.vault (id bigint, key text, value bytea);"]
    for index, (key, value) in enumerate(rows):
        lines.append("INSERT INTO public.vault VALUES (%d, '%s', '\\x%s');" % (index + 1, key, value.hex()))
    return "\n".join(lines + ["-- PostgreSQL database dump complete", ""])


def vault_digest(dump):
    """What `VAULT_STATE_SQL` returns for the rows of a loaded dump."""
    rows = re.findall(r"INSERT INTO public\.vault VALUES \(\d+, '([^']*)', '\\x([0-9a-f]*)'\);", dump)
    parts = "".join(hashlib.md5(("%s:%s" % row).encode("utf-8")).hexdigest() for row in rows)
    return "%d:%s" % (len(rows), hashlib.md5(parts.encode("utf-8")).hexdigest())


VAULT_STATE = "%smega2:%s" % (br.VAULT_STATE_PREFIX, vault_digest(vault_dump()))


def build_trial_archive(path, *, marker=VAULT_STATE, identity=None, dump=None, core_key=CORE_KEY):
    """A complete unbound archive: dumps, unseal key and the recorded Vault state."""
    identity = identity or identity_document(False)
    members = [{"name": "payload/data/0.txt", "data": "alpha", "mode": 0o600}]
    for database in sorted(identity["databases"]):
        members.append({"name": br.managed_export_name(database), "data": dump or vault_dump(), "mode": 0o600})
    if core_key is not None:
        members.append({"name": "runtime/var-lib-mega2/vault/core_key.json", "data": core_key, "mode": 0o600})
    if marker is not None:
        members.append({"name": br.VAULT_MARKER_MEMBER, "data": marker, "mode": 0o600})
    members.append({"name": br.PG_IDENTITY_FILE, "data": json.dumps(identity), "mode": 0o600})
    return br.write_archive(path, members, extra={"tx_id": "tx-verify"})


def rewrite_member(path, mutate, *, manifest=None):
    """Rewrite archive members. The sidecar is refreshed only when asked."""
    with tarfile.open(path, "r:gz") as archive:
        entries = [(member, archive.extractfile(member).read()) for member in archive.getmembers()]
    os.chmod(path, 0o600)
    with tarfile.open(path, "w:gz") as archive:
        for member, data in entries:
            if member.name == "manifest.json":
                body = manifest(data) if manifest is not None else data
                info = tarfile.TarInfo(member.name)
                info.mode = member.mode
                info.mtime = member.mtime
                info.size = len(body)
                archive.addfile(info, io.BytesIO(body))
                continue
            info = tarfile.TarInfo(member.name)
            info.mode = member.mode
            info.mtime = member.mtime
            body = mutate(member.name, data)
            info.size = len(body)
            archive.addfile(info, io.BytesIO(body))
    os.chmod(path, 0o600)


def identity_document(binding=True, datname="mega2"):
    oid = 16384
    return {
        "schema": br.PG_IDENTITY_SCHEMA,
        "captured_at": "2026-12-17T00:00:00Z",
        "system_identifier": "7000000000000000001",
        "has_mst2_physical_identity_binding": binding,
        "databases": {
            datname: {
                "datname": datname,
                "oid": oid,
                "database_oid": oid,
                "namespace_database_oid": oid if binding else None,
                "namespace_database_name": datname if binding else None,
                "system_identifier": "7000000000000000001",
                "mst2_metadata_namespace": binding,
                "mst2_metadata_family_identity": binding,
                "has_mst2_physical_identity_binding": binding,
                "source_fingerprint": "ab" * 32,
            }
        },
    }


def rss_bytes():
    usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform == "darwin":
        return int(usage)
    return int(usage) * 1024


def shipped_verify(archive):
    """Run the shipped offline entry `./deploy-local.sh --stream-verify`."""
    script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        [str(script), "--stream-verify", str(archive)],
        check=False, capture_output=True, text=True, env=env,
    )
    if proc.returncode != 0:
        raise AssertionError("shipped verifier failed: %s%s" % (proc.stdout, proc.stderr))
    report = json.loads(proc.stdout)
    if "members" not in report and "member_count" in report:
        report["members"] = report["member_count"]
    return report


def refresh_anchor(path):
    index_sha = None
    with tarfile.open(path, "r:gz") as archive:
        for member in archive:
            if member.name == "manifest.json":
                index_sha = hashlib.sha256(archive.extractfile(member).read()).hexdigest()
                break
    plant_anchor(path, index_sha=index_sha)


def rewrite_pax(path, headers):
    with tarfile.open(path, "r:gz") as archive:
        entries = [(member, archive.extractfile(member).read()) for member in archive.getmembers()]
    os.chmod(path, 0o600)
    with tarfile.open(path, "w:gz", format=tarfile.PAX_FORMAT) as archive:
        for index, (member, data) in enumerate(entries):
            info = tarfile.TarInfo(member.name)
            info.mode = member.mode
            info.mtime = 0
            info.size = len(data)
            if index == 1:
                info.pax_headers = dict(headers)
            archive.addfile(info, io.BytesIO(data))
    os.chmod(path, 0o600)
    refresh_anchor(path)


class ArchiveVerificationTests(unittest.TestCase):
    def test_dl46_verify_reads_every_member_header(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "backup.tar.gz"
            build_archive(path)
            record = br.verify_archive(path)
            self.assertTrue(record["ok"])
            self.assertEqual(record["member_count"], 4)
            self.assertEqual(
                [member["name"] for member in record["members"]],
                ["payload/data/0.txt", "payload/data/1.txt", br.VAULT_MARKER_MEMBER, br.PG_IDENTITY_FILE],
            )
            for member in record["members"]:
                self.assertEqual(member["mode"], 0o600)
            self.assertEqual(record["bundle_kind"], "backup")
            self.assertTrue(record["memory_limited"])
            self.assertLess(record["peak_buffer"], br.STREAM_MEMORY_LIMIT)

            # Sorting these names requires a three-slot cycle. The result
            # must retain tar order and each file's own header and digest.
            unordered = Path(tmp) / "unordered.tar.gz"
            specs = [
                {"name": "payload/c", "data": b"ccc", "mode": 0o600},
                {"name": "payload/a", "data": b"a", "mode": 0o400},
                {"name": "payload/b", "data": b"bb", "mode": 0o600},
            ]
            br.write_archive(unordered, specs)
            rows = br.verify_archive(unordered)["members"]
            self.assertEqual(rows[:], [
                {"name": item["name"], "size": len(item["data"]), "mode": item["mode"],
                 "sha256": hashlib.sha256(item["data"]).hexdigest()}
                for item in specs
            ])

    def test_dl46_verify_refuses_a_single_tampered_byte(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "backup.tar.gz"
            build_archive(path)
            def mutate_one(name, data):
                if name != "payload/data/0.txt":
                    return data
                if len(data) > 3:
                    return data[:2] + b"X" + data[3:]
                return b"X" + data[1:]

            rewrite_member(path, mutate_one)
            with self.assertRaises(br.BackupError) as caught:
                br.verify_archive(path)
            self.assertEqual(caught.exception.code, "ARCHIVE_TAMPERED")

    def test_dl46_verify_refuses_a_tampered_manifest_byte_and_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "backup.tar.gz"
            build_archive(path)
            rewrite_member(path, lambda name, data: data, manifest=lambda data: data.replace(b"tx-verify", b"tx-verifX", 1))
            with self.assertRaises(br.BackupError) as caught:
                br.verify_archive(path)
            self.assertEqual(caught.exception.code, "ARCHIVE_INDEX_TAMPERED")

            path2 = Path(tmp) / "mode.tar.gz"
            build_archive(path2)
            with tarfile.open(path2, "r:gz") as archive:
                entries = [(member, archive.extractfile(member).read()) for member in archive.getmembers()]
            os.chmod(path2, 0o600)
            with tarfile.open(path2, "w:gz") as archive:
                for member, data in entries:
                    info = tarfile.TarInfo(member.name)
                    info.mode = 0o644 if member.name == "manifest.json" else member.mode
                    info.mtime = member.mtime
                    info.size = len(data)
                    archive.addfile(info, io.BytesIO(data))
            os.chmod(path2, 0o600)
            with self.assertRaises(br.BackupError) as caught_mode:
                br.verify_archive(path2)
            self.assertEqual(caught_mode.exception.code, "ARCHIVE_MEMBER_MISMATCH")

    def test_dl46_verify_command_returns_nonzero_on_tamper(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "backup.tar.gz"
            build_archive(path)
            rewrite_member(path, lambda name, data: b"Z" + data[1:])
            err = io.StringIO()
            code = br.verify_command({"archive": str(path)}, out=io.StringIO(), err=err)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "ARCHIVE_TAMPERED")
            ok = Path(tmp) / "ok.tar.gz"
            build_archive(ok)
            out = io.StringIO()
            self.assertEqual(br.verify_command({"archive": str(ok)}, out=out, err=io.StringIO()), 0)
            self.assertEqual(json.loads(out.getvalue())["classification"], "ARCHIVE_INTEGRITY")
            missing = Path(tmp) / "missing-identity.tar.gz"
            build_archive(missing, identity=None)
            out_missing = io.StringIO()
            self.assertEqual(br.verify_command({"archive": str(missing)}, out=out_missing, err=io.StringIO()), 0)
            self.assertEqual(json.loads(out_missing.getvalue())["classification"], "ARCHIVE_INTEGRITY_UNKNOWN")

    def test_dl46_verify_refuses_a_missing_archive(self):
        with self.assertRaises(br.BackupError) as caught:
            br.verify_archive("/nonexistent/backup.tar.gz")
        self.assertEqual(caught.exception.code, "BACKUP_ARCHIVE_MISSING")
        err = io.StringIO()
        self.assertEqual(br.verify_command({"archive": None}, out=io.StringIO(), err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "BACKUP_ARCHIVE_MISSING")

    def test_dl46_verify_streams_an_archive_larger_than_the_memory_bound(self):
        with tempfile.TemporaryDirectory() as tmp:
            big = Path(tmp) / "big.bin"
            chunk = b"\x00" * (1024 * 1024)
            with open(big, "wb") as handle:
                for _ in range(40):
                    handle.write(chunk)
            os.chmod(big, 0o600)
            path = Path(tmp) / "big.tar.gz"
            br.write_archive(path, [
                {"name": "payload/big.bin", "path": str(big), "mode": 0o600},
                {"name": br.VAULT_MARKER_MEMBER, "data": "vault-readable", "mode": 0o600},
            ])
            tracemalloc.start()
            verified = br.verify_archive(path)
            _current, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            self.assertTrue(verified["ok"])
            self.assertEqual(verified["members"][0]["size"], 40 * 1024 * 1024)
            self.assertLess(verified["peak_buffer"], br.STREAM_MEMORY_LIMIT)
            self.assertLess(peak, br.STREAM_MEMORY_LIMIT)
            self.assertTrue(verified["memory_limited"])
            self.assertEqual(verified["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())

    def test_dl46_verify_refuses_metadata_expansion_and_keeps_rss_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "meta.tar.gz"
            payload = b"x"
            index = {
                "schema": br.ARCHIVE_SCHEMA,
                "bundle_kind": "backup",
                "created_at": "2026-12-17T00:00:00Z",
                "members": [{
                    "name": "payload/x",
                    "size": 1,
                    "sha256": hashlib.sha256(payload).hexdigest(),
                    "mode": 0o600,
                    "classification": "payload",
                }],
                "extra": {"a": [{} for _ in range(1000000)]},
            }
            raw = json.dumps(index, separators=(",", ":")).encode("utf-8")
            self.assertLess(len(raw), br.ARCHIVE_INDEX_LIMIT)
            with tarfile.open(path, "w:gz") as archive:
                header = tarfile.TarInfo("manifest.json")
                header.size = len(raw)
                header.mode = 0o600
                header.mtime = 0
                archive.addfile(header, io.BytesIO(raw))
                info = tarfile.TarInfo("payload/x")
                info.size = 1
                info.mode = 0o600
                info.mtime = 0
                archive.addfile(info, io.BytesIO(payload))
            os.chmod(path, 0o600)
            plant_anchor(path, index_sha=hashlib.sha256(raw).hexdigest())
            report = shipped_verify(path)
            self.assertEqual(report["code"], "ARCHIVE_METADATA_EXPANSION")
            self.assertLess(report["rss"], br.STREAM_MEMORY_LIMIT)
            with self.assertRaises(br.BackupError) as caught:
                br.verify_archive(path)
            self.assertEqual(caught.exception.code, "ARCHIVE_METADATA_EXPANSION")

    def test_dl46_payload_rss_stays_strictly_below_the_limit_delta(self):
        with tempfile.TemporaryDirectory() as tmp:
            big = Path(tmp) / "big.bin"
            with open(big, "wb") as handle:
                handle.write(b"\x01" * (33 * 1024 * 1024))
            os.chmod(big, 0o600)
            path = Path(tmp) / "big.tar.gz"
            br.write_archive(path, [{"name": "payload/big.bin", "path": str(big), "mode": 0o600}])
            report = shipped_verify(path)
            self.assertEqual(report["code"], "OK")
            self.assertTrue(report["ok"])
            self.assertLess(report["peak"], br.STREAM_MEMORY_LIMIT)
            self.assertLess(report["rss"], br.STREAM_MEMORY_LIMIT)

    def test_dl46_bound_and_unbound_archives_classify_from_the_member(self):
        with tempfile.TemporaryDirectory() as tmp:
            bound_path = Path(tmp) / "bound.tar.gz"
            build_archive(bound_path, identity=identity_document(True))
            out = io.StringIO()
            code = br.verify_command({"archive": str(bound_path)}, out=out, err=io.StringIO())
            self.assertEqual(code, 0)
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["classification"], "ARCHIVE_INTEGRITY_ONLY")
            self.assertFalse(payload["rollback_proven"])
            unbound_path = Path(tmp) / "unbound.tar.gz"
            build_archive(unbound_path, identity=identity_document(False))
            out2 = io.StringIO()
            self.assertEqual(br.verify_command({"archive": str(unbound_path)}, out=out2, err=io.StringIO()), 0)
            self.assertEqual(json.loads(out2.getvalue())["classification"], "ARCHIVE_INTEGRITY")
            broken = Path(tmp) / "broken.tar.gz"
            bad = b"{not-json"
            br.write_archive(broken, [
                {"name": "payload/data/0.txt", "data": "alpha", "mode": 0o600},
                {"name": br.PG_IDENTITY_FILE, "data": bad, "mode": 0o600},
            ])
            with self.assertRaises(br.BackupError) as caught:
                br.verify_archive(broken)
            self.assertEqual(caught.exception.code, "PG_IDENTITY_UNREADABLE")

    def test_dl46_verify_refuses_header_and_index_contract_breaks(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "backup.tar.gz"
            build_archive(path)

            missing = Path(tmp) / "missing-index.tar.gz"
            with tarfile.open(missing, "w:gz") as archive:
                info = tarfile.TarInfo("payload/x")
                info.size = 1
                info.mode = 0o600
                info.mtime = 0
                archive.addfile(info, io.BytesIO(b"x"))
            os.chmod(missing, 0o600)
            plant_anchor(missing)
            with self.assertRaises(br.BackupError) as caught:
                br.verify_archive(missing)
            self.assertEqual(caught.exception.code, "ARCHIVE_INDEX_MISSING")

            extra = Path(tmp) / "extra.tar.gz"
            build_archive(extra)
            with tarfile.open(extra, "r:gz") as archive:
                entries = [(member, archive.extractfile(member).read()) for member in archive.getmembers()]
            os.chmod(extra, 0o600)
            with tarfile.open(extra, "w:gz") as archive:
                for member, data in entries:
                    archive.addfile(member, io.BytesIO(data))
                info = tarfile.TarInfo("payload/extra.txt")
                info.size = 1
                info.mode = 0o600
                info.mtime = 0
                archive.addfile(info, io.BytesIO(b"z"))
            os.chmod(extra, 0o600)
            with self.assertRaises(br.BackupError) as caught_extra:
                br.verify_archive(extra)
            self.assertEqual(caught_extra.exception.code, "ARCHIVE_MEMBER_MISMATCH")

            typed = Path(tmp) / "dir.tar.gz"
            build_archive(typed)
            with tarfile.open(typed, "r:gz") as archive:
                entries = [(member, archive.extractfile(member).read()) for member in archive.getmembers()]
            os.chmod(typed, 0o600)
            with tarfile.open(typed, "w:gz") as archive:
                for member, data in entries:
                    if member.name == "payload/data/0.txt":
                        info = tarfile.TarInfo(member.name)
                        info.type = tarfile.DIRTYPE
                        info.mode = member.mode
                        info.mtime = 0
                        archive.addfile(info)
                    else:
                        archive.addfile(member, io.BytesIO(data))
            os.chmod(typed, 0o600)
            with self.assertRaises(br.BackupError) as caught_type:
                br.verify_archive(typed)
            self.assertEqual(caught_type.exception.code, "ARCHIVE_MEMBER_TYPE")

            for field, value in (("mode", 0o644), ("size", 99), ("name", "payload/data/renamed.txt")):
                mutated = Path(tmp) / ("hdr-%s.tar.gz" % field)
                build_archive(mutated)
                with tarfile.open(mutated, "r:gz") as archive:
                    entries = [(member, archive.extractfile(member).read()) for member in archive.getmembers()]
                os.chmod(mutated, 0o600)
                with tarfile.open(mutated, "w:gz") as archive:
                    for member, data in entries:
                        info = tarfile.TarInfo(member.name)
                        info.mode = member.mode
                        info.mtime = member.mtime
                        info.size = len(data)
                        if member.name == "payload/data/0.txt":
                            if field == "mode":
                                info.mode = value
                            elif field == "name":
                                info.name = value
                            elif field == "size":
                                data = data + b"!"
                                info.size = len(data)
                        archive.addfile(info, io.BytesIO(data))
                os.chmod(mutated, 0o600)
                with self.assertRaises(br.BackupError) as caught_hdr:
                    br.verify_archive(mutated)
                self.assertIn(caught_hdr.exception.code, ("ARCHIVE_MEMBER_MISMATCH", "ARCHIVE_TAMPERED"))

            link = Path(tmp) / "link.tar.gz"
            build_archive(path)
            os.symlink(path, link)
            with self.assertRaises(br.BackupError) as caught_link:
                br.verify_archive(link)
            self.assertEqual(caught_link.exception.code, "UNSAFE_PATH")

            wide = Path(tmp) / "wide.tar.gz"
            build_archive(wide)
            os.chmod(wide, 0o644)
            with self.assertRaises(br.BackupError) as caught_wide:
                br.verify_archive(wide)
            self.assertEqual(caught_wide.exception.code, "ARCHIVE_MODE_UNSAFE")

            huge = Path(tmp) / "huge-index.tar.gz"
            blob = b"{" + (b" " * (br.ARCHIVE_INDEX_LIMIT + 8)) + b"}"
            with tarfile.open(huge, "w:gz") as archive:
                header = tarfile.TarInfo("manifest.json")
                header.size = len(blob)
                header.mode = 0o600
                header.mtime = 0
                archive.addfile(header, io.BytesIO(blob))
            os.chmod(huge, 0o600)
            plant_anchor(huge)
            with self.assertRaises(br.BackupError) as caught_huge:
                br.verify_archive(huge)
            self.assertEqual(caught_huge.exception.code, "ARCHIVE_INDEX_TOO_LARGE")

    def test_dl46_verify_refuses_corrupt_and_unsafe_archives(self):
        with tempfile.TemporaryDirectory() as tmp:
            corrupt = Path(tmp) / "corrupt.tar.gz"
            corrupt.write_bytes(b"not-a-gzip-stream")
            os.chmod(corrupt, 0o600)
            plant_anchor(corrupt)
            with self.assertRaises(br.BackupError) as caught:
                br.verify_archive(corrupt)
            self.assertEqual(caught.exception.code, "ARCHIVE_CORRUPT")

            unsafe = Path(tmp) / "unsafe.tar.gz"
            with tarfile.open(unsafe, "w:gz") as archive:
                info = tarfile.TarInfo("../escape.txt")
                info.size = 1
                info.mode = 0o600
                archive.addfile(info, io.BytesIO(b"x"))
            os.chmod(unsafe, 0o600)
            plant_anchor(unsafe)
            with self.assertRaises(br.BackupError) as caught2:
                br.verify_archive(unsafe)
            self.assertEqual(caught2.exception.code, "ARCHIVE_MEMBER_UNSAFE")

            bad_index = Path(tmp) / "bad-index.tar.gz"
            idx = json.dumps({
                "schema": br.ARCHIVE_SCHEMA,
                "bundle_kind": "backup",
                "members": [{"name": "a.txt", "size": "bad", "mode": 0o600, "sha256": "0" * 64}],
            }).encode("utf-8")
            with tarfile.open(bad_index, "w:gz") as archive:
                mi = tarfile.TarInfo("manifest.json")
                mi.size = len(idx)
                mi.mode = 0o600
                mi.mtime = 0
                archive.addfile(mi, io.BytesIO(idx))
                ai = tarfile.TarInfo("a.txt")
                ai.size = 1
                ai.mode = 0o600
                ai.mtime = 0
                archive.addfile(ai, io.BytesIO(b"a"))
            os.chmod(bad_index, 0o600)
            plant_anchor(bad_index, index_sha=hashlib.sha256(idx).hexdigest())
            with self.assertRaises(br.BackupError) as caught3:
                br.verify_archive(bad_index)
            self.assertEqual(caught3.exception.code, "ARCHIVE_MEMBER_MISMATCH")

    def test_dl46_reported_digest_matches_the_verified_stream(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "backup.tar.gz"
            built = build_archive(path)
            record = br.verify_archive(path)
            self.assertEqual(record["sha256"], built["sha256"])
            self.assertEqual(record["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())

    def test_dl46_readonly_backup_case_skips_and_refuses_direct_calls(self):
        skipped = test_readonly.backup_cases({})
        self.assertEqual(skipped[0].skip_reason, "no-archive-configured")
        with self.assertRaises(test_readonly.ProbeError) as caught:
            test_readonly._case_backup_archive({}, None)
        self.assertEqual(caught.exception.code, "BACKUP_ARCHIVE_UNCONFIGURED")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "backup.tar.gz"
            build_archive(path)
            configured = test_readonly.backup_cases({"backup": {"archive": str(path)}})
            self.assertEqual(configured[0].skip_reason, "")
            record = test_readonly._case_backup_archive({"backup": {"archive": str(path)}}, None)
            self.assertTrue(record["ok"])


class LoadedVaultTests(unittest.TestCase):
    """DL-46: the unbound trial must load the archive, not echo its marker."""

    def refuse(self, code, docker=None, **archive):
        docker = docker or FakeDocker()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "backup.tar.gz"
            build_trial_archive(path, **archive)
            with self.assertRaises(br.BackupError) as caught:
                br.trial_restore(docker, image=PG_IMAGE, work_root=Path(tmp) / "trial", archive=path)
        self.assertEqual(caught.exception.code, code)
        self.assertEqual((docker.containers, docker.volumes), (set(), set()))
        return docker

    def test_dl46_intact_marker_over_damaged_vault_state_is_refused(self):
        self.refuse("VAULT_UNREADABLE", dump=vault_dump(VAULT_ROWS[:1]))
        self.refuse("VAULT_UNREADABLE", dump=vault_dump(((VAULT_ROWS[0][0], b"other"), VAULT_ROWS[1])))
        self.refuse("VAULT_UNREADABLE", dump="CREATE TABLE public.other (a int);\n")
        self.refuse("TRIAL_DATABASE_LOAD_FAILED", dump="-- PostgreSQL database dump\n")

    def test_dl46_vault_without_its_unseal_key_is_refused(self):
        self.refuse("VAULT_UNREADABLE", core_key=None)
        self.refuse("VAULT_UNREADABLE", core_key='{"secret_shares": []}')
        self.refuse("VAULT_UNREADABLE", core_key="not json")

    def test_dl46_constant_marker_and_unpinned_image_start_nothing(self):
        self.assertEqual(self.refuse("VAULT_VALUE_ABSENT", marker="mega2-unbound-trial-marker").calls, [])
        for image, code in ((None, "TRIAL_IMAGES_MISSING"), ("postgres:16", "TRIAL_IMAGE_NOT_FIXED")):
            docker = FakeDocker()
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "backup.tar.gz"
                build_trial_archive(path)
                with self.assertRaises(br.BackupError) as caught:
                    br.trial_restore(docker, image=image, work_root=Path(tmp) / "trial", archive=path)
            self.assertEqual(caught.exception.code, code)
            self.assertEqual(docker.calls, [])

    def test_dl46_cli_uses_the_pinned_postgres_image_and_never_pulls(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "backup.tar.gz"
            build_trial_archive(path)
            docker = FakeDocker()
            out, err = io.StringIO(), io.StringIO()
            options = {"archive": str(path), "trial_restore": True, "drivers": {
                "docker": docker, "work_root": str(Path(tmp) / "trial"),
            }}
            with unittest.mock.patch.dict(os.environ, {"DL_TRIAL_IMAGES": json.dumps({"mega2": "sha256:" + "ab" * 32})}):
                self.assertEqual(br.verify_command(options, out=out, err=err), 2)
                self.assertEqual(json.loads(err.getvalue())["error"]["code"], "TRIAL_IMAGES_MISSING")
                self.assertEqual(docker.calls, [])
                os.environ["DL_TRIAL_IMAGES"] = json.dumps({"mega2": "sha256:" + "ab" * 32, "postgres": PG_IMAGE})
                self.assertEqual(br.verify_command(options, out=out, err=err), 0, err.getvalue())
            start = [call for call in docker.calls if call[0] == "run"][0]
            self.assertEqual((start[-1], start[start.index("--pull") + 1]), (PG_IMAGE, "never"))
            self.assertEqual(json.loads(out.getvalue())["trial_databases"], ["mega2"])

    def test_dl46_missing_roles_are_created_until_the_dump_loads(self):
        class RoleDocker(FakeDocker):
            roles = ()

            def _postgres(self, argv, payload):
                if "createuser" in argv:
                    self.roles += (argv[-1],)
                    return 0, "", ""
                if payload is not None:
                    for role in ("own er", "vt_reader"):
                        if role not in self.roles:
                            return 3, "", 'psql:<stdin>:9: ERROR:  role "%s" does not exist' % role
                return super()._postgres(argv, payload)

        docker = RoleDocker()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "backup.tar.gz"
            build_trial_archive(path)
            result = br.trial_restore(docker, image=PG_IMAGE, work_root=Path(tmp) / "trial", archive=path)
        self.assertTrue(result["vault_readable"])
        self.assertEqual(docker.roles, ("own er", "vt_reader"))


class TrialRestoreTests(unittest.TestCase):
    def test_dl46_trial_restore_reads_vault_on_a_fresh_isolated_volume(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "backup.tar.gz"
            build_trial_archive(archive)
            root = Path(tmp) / "trial"
            root.mkdir()
            os.chmod(root, 0o755)
            docker = FakeDocker()
            result = br.trial_restore(docker, image=PG_IMAGE, work_root=root, archive=archive)
            self.assertTrue(result["vault_readable"])
            self.assertEqual(result["vault_value"], VAULT_STATE)
            self.assertEqual(list(result["databases"]), ["mega2"])
            self.assertTrue(result["live_untouched"])
            self.assertFalse(result["rollback_proven"])
            self.assertTrue(result["container"].startswith("dltest-trial-"))
            self.assertTrue(result["volume"].startswith("dltest-trial-"))
            self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o755)
            run_calls = [call for call in docker.calls if call[0] == "run"]
            self.assertEqual(len(run_calls), 1)
            argv = run_calls[0]
            self.assertEqual(argv[argv.index("--network") + 1], "none")
            self.assertNotIn("--publish", argv)
            mount = argv[argv.index("-v") + 1]
            self.assertTrue(mount.startswith(result["volume"] + ":"))
            self.assertNotIn(br.LIVE_DATA_VOLUME, mount)
            self.assertEqual(docker.containers, set())
            self.assertEqual(docker.volumes, set())
            loads = [call for call in docker.calls if call[:2] == ["exec", "-i"]]
            self.assertEqual(len(loads), 1)
            self.assertTrue(loads[0][2].startswith("cid-"))
            reads = [call for call in docker.calls if call[-1] == br.VAULT_STATE_SQL % "public"]
            self.assertEqual([call[1] for call in reads], [loads[0][2]])
            self.assertEqual(sorted(result["removed"]), sorted([result["container"], result["volume"]]))
            self.assertEqual(result["live_digest_before"], result["live_digest_after"])
            self.assertTrue(result["live_digest_before"])
            for call in docker.calls:
                joined = " ".join(call)
                if call[:2] == ["volume", "inspect"] and call[-1] == br.LIVE_DATA_VOLUME:
                    continue
                self.assertNotIn(br.LIVE_DATA_VOLUME, joined)
                self.assertNotIn("mega2_mega2-data", joined)
            self.assertNotIn(br.LIVE_DATA_VOLUME, docker.volumes)

    def test_dl46_trial_restore_fails_when_vault_is_sealed_or_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "backup.tar.gz"
            build_trial_archive(archive)
            sealed = FakeDocker(probe_out="sealed")
            with self.assertRaises(br.BackupError) as caught:
                br.trial_restore(sealed, image=PG_IMAGE, work_root=Path(tmp) / "trial", archive=archive)
            self.assertEqual(caught.exception.code, "VAULT_UNREADABLE")
            self.assertEqual(sealed.containers, set())
            self.assertEqual(sealed.volumes, set())
            missing = FakeDocker(probe_rc=1, probe_out="")
            with self.assertRaises(br.BackupError) as caught_missing:
                br.trial_restore(missing, image=PG_IMAGE, work_root=Path(tmp) / "trial2", archive=archive)
            self.assertEqual(caught_missing.exception.code, "VAULT_UNREADABLE")

    def test_dl46_trial_restore_refuses_a_name_collision_and_keeps_the_existing_volume(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "backup.tar.gz"
            build_trial_archive(archive)
            docker = FakeDocker()
            docker.volumes.add("dltest-trial-same-data")
            with self.assertRaises(br.BackupError) as caught:
                br.trial_restore(docker, image=PG_IMAGE, work_root=Path(tmp) / "trial", archive=archive, token="same")
            self.assertEqual(caught.exception.code, "TRIAL_NAME_COLLISION")
            self.assertIn("dltest-trial-same-data", docker.volumes)
            self.assertFalse(any(call[:2] == ["volume", "rm"] for call in docker.calls))

    def test_dl46_trial_restore_cleans_up_after_a_failed_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "backup.tar.gz"
            build_trial_archive(archive)
            docker = FakeDocker(run_rc=125)
            with self.assertRaises(br.BackupError) as caught:
                br.trial_restore(docker, image=PG_IMAGE, work_root=Path(tmp) / "trial", archive=archive, token="partial")
            self.assertEqual(caught.exception.code, "TRIAL_START_FAILED")
            self.assertEqual(docker.containers, set())
            self.assertEqual(docker.volumes, set())

    def test_dl46_trial_restore_removes_its_containers_after_an_interrupt(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "backup.tar.gz"
            build_trial_archive(archive)
            docker = FakeDocker()

            def interrupt():
                raise KeyboardInterrupt("operator cancelled")

            with self.assertRaises(KeyboardInterrupt):
                br.trial_restore(docker, image=PG_IMAGE, work_root=Path(tmp) / "trial", archive=archive, interrupt=interrupt)
            removes = [call for call in docker.calls if call[0] in ("rm", "volume")]
            self.assertTrue(any(call[0] == "rm" for call in removes))
            self.assertTrue(any(call[:2] == ["volume", "rm"] for call in removes))
            self.assertEqual(docker.containers, set())
            self.assertEqual(docker.volumes, set())

    def test_dl46_trial_restore_reports_cleanup_residue(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "backup.tar.gz"
            build_trial_archive(archive)
            docker = FakeDocker(cleanup_rc=1)
            with self.assertRaises(br.BackupError) as caught:
                br.trial_restore(docker, image=PG_IMAGE, work_root=Path(tmp) / "trial", archive=archive)
            self.assertEqual(caught.exception.code, "TRIAL_CLEANUP_FAILED")
            self.assertTrue(docker.containers or docker.volumes)

    def test_dl46_backup_verify_cli_stays_closed(self):
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = br.main(["verify", "/nonexistent.tar.gz"])
        self.assertEqual(code, 2)
        payload = json.loads(err.getvalue())
        self.assertIs(br.BACKUP_VERIFY_CLI_OPEN, True)
        self.assertEqual(payload["error"]["code"], "BACKUP_ARCHIVE_MISSING")

    def test_dl46_delete_partial_archive_removes_sidecar_and_leaves_the_directory_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mega2-backup.tar.gz"
            build_archive(path)
            self.assertTrue(br.archive_anchor_path(path).is_file())
            self.assertTrue(br.delete_partial_archive(path))
            self.assertEqual(sorted(Path(tmp).iterdir()), [])

    def test_dl46_sidecar_directory_does_not_publish_a_half_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mega2-backup.tar.gz"
            anchor = br.archive_anchor_path(path)
            anchor.mkdir()
            with self.assertRaises(br.BackupError) as caught:
                build_archive(path)
            self.assertEqual(caught.exception.code, "ARCHIVE_ANCHOR_UNSAFE")
            self.assertFalse(path.exists())
            self.assertTrue(anchor.is_dir())
            self.assertEqual(list(anchor.iterdir()), [])

    def test_dl46_failed_sidecar_publish_restores_the_previous_pair(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mega2-backup.tar.gz"
            build_archive(path)
            original = path.read_bytes()
            original_anchor = br.archive_anchor_path(path).read_bytes()
            real_replace = os.replace

            def fail_anchor(src, dst):
                base = os.path.basename(src)
                if base.endswith(".anchor") and not base.endswith(".prev-anchor") and str(dst).endswith(".sha256"):
                    raise OSError("sidecar publish failed")
                return real_replace(src, dst)

            os.replace = fail_anchor
            try:
                with self.assertRaises(OSError):
                    build_archive(path, payloads=("changed",))
            finally:
                os.replace = real_replace
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(br.archive_anchor_path(path).read_bytes(), original_anchor)
            self.assertEqual(sorted(p.name for p in Path(tmp).iterdir()), [path.name, path.name + ".sha256"])

    def test_dl46_oversized_sidecar_and_nonbmp_manifest_stay_under_32mib(self):
        with tempfile.TemporaryDirectory() as tmp:
            padded = Path(tmp) / "padded.tar.gz"
            build_archive(padded)
            anchor = br.archive_anchor_path(padded)
            with open(anchor, "ab") as handle:
                handle.write(b" " * (40 * 1024 * 1024))
            os.chmod(anchor, 0o600)
            wide = Path(tmp) / "wide-manifest.tar.gz"
            blob = "\U0001F600" + ("a" * (4 * 1024 * 1024 - 200))
            index = {
                "schema": br.ARCHIVE_SCHEMA,
                "bundle_kind": "backup",
                "members": [],
                "extra": {"s": blob},
            }
            raw = json.dumps(index, ensure_ascii=False).encode("utf-8")
            self.assertGreater(len(raw), 3 * 1024 * 1024)
            self.assertLess(len(raw), br.ARCHIVE_INDEX_LIMIT)
            with tarfile.open(wide, "w:gz") as archive:
                header = tarfile.TarInfo("manifest.json")
                header.size = len(raw)
                header.mode = 0o600
                header.mtime = 0
                archive.addfile(header, io.BytesIO(raw))
            os.chmod(wide, 0o600)
            plant_anchor(wide, index_sha=hashlib.sha256(raw).hexdigest())
            padded_report = shipped_verify(padded)
            wide_report = shipped_verify(wide)
            self.assertLess(padded_report["rss"], br.STREAM_MEMORY_LIMIT)
            self.assertLess(wide_report["rss"], br.STREAM_MEMORY_LIMIT)
            self.assertEqual(padded_report["code"], "ARCHIVE_ANCHOR_TOO_LARGE")
            wide_code = wide_report["code"]
            if wide_code == "OK":
                self.assertTrue(wide_report["ok"])
            else:
                self.assertEqual(wide_code, "ARCHIVE_METADATA_EXPANSION")

    def test_dl46_archive_sha_mtime_trailing_and_replaced_are_distinct(self):
        with tempfile.TemporaryDirectory() as tmp:
            flipped = Path(tmp) / "flip.tar.gz"
            build_archive(flipped)
            raw = bytearray(flipped.read_bytes())
            raw[5] ^= 0x5A
            flipped.write_bytes(raw)
            os.chmod(flipped, 0o600)
            with self.assertRaises(br.BackupError) as caught_flip:
                br.verify_archive(flipped)
            self.assertEqual(caught_flip.exception.code, "ARCHIVE_ANCHOR_MISMATCH")

            stale = Path(tmp) / "mtime.tar.gz"
            build_archive(stale)
            with tarfile.open(stale, "r:gz") as archive:
                entries = [(member, archive.extractfile(member).read()) for member in archive.getmembers()]
            os.chmod(stale, 0o600)
            with tarfile.open(stale, "w:gz") as archive:
                for member, data in entries:
                    info = tarfile.TarInfo(member.name)
                    info.mode = member.mode
                    info.mtime = 5 if member.name == "payload/data/0.txt" else 0
                    info.size = len(data)
                    archive.addfile(info, io.BytesIO(data))
            os.chmod(stale, 0o600)
            with self.assertRaises(br.BackupError) as caught_mtime:
                br.verify_archive(stale)
            self.assertEqual(caught_mtime.exception.code, "ARCHIVE_MEMBER_MISMATCH")

            trailed = Path(tmp) / "trail.tar.gz"
            build_archive(trailed)
            with open(trailed, "ab") as handle:
                handle.write(b"\ntrailing")
            os.chmod(trailed, 0o600)
            with self.assertRaises(br.BackupError) as caught_trail:
                br.verify_archive(trailed)
            self.assertEqual(caught_trail.exception.code, "ARCHIVE_ANCHOR_MISMATCH")

            replaced = Path(tmp) / "replaced.tar.gz"
            build_archive(replaced)
            original_lstat = os.lstat
            def bumped(target, *args, **kwargs):
                info = original_lstat(target, *args, **kwargs)
                if os.fspath(target) == os.fspath(replaced):
                    fields = list(info)
                    fields[stat.ST_INO] = info.st_ino + 1
                    return os.stat_result(fields)
                return info
            os.lstat = bumped
            try:
                with self.assertRaises(br.BackupError) as caught_replaced:
                    br.verify_archive(replaced)
            finally:
                os.lstat = original_lstat
            self.assertEqual(caught_replaced.exception.code, "ARCHIVE_REPLACED")

    def test_dl46_missing_sidecar_and_wrong_bundle_kinds_refuse_before_a_verdict(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing-sidecar.tar.gz"
            build_trial_archive(missing)
            br.archive_anchor_path(missing).unlink()
            with self.assertRaises(br.BackupError) as caught_missing:
                br.verify_archive(missing)
            self.assertEqual(caught_missing.exception.code, "ARCHIVE_ANCHOR_MISSING")
            err = io.StringIO()
            self.assertEqual(br.verify_command({"archive": str(missing)}, out=io.StringIO(), err=err), 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "ARCHIVE_ANCHOR_MISSING")

            def rewrite_kind(path, mutator):
                with tarfile.open(path, "r:gz") as archive:
                    entries = [(member, archive.extractfile(member).read()) for member in archive.getmembers()]
                index_raw = None
                os.chmod(path, 0o600)
                with tarfile.open(path, "w:gz") as archive:
                    for member, data in entries:
                        body = mutator(data) if member.name == "manifest.json" else data
                        if member.name == "manifest.json":
                            index_raw = body
                        info = tarfile.TarInfo(member.name)
                        info.mode = member.mode
                        info.mtime = 0
                        info.size = len(body)
                        archive.addfile(info, io.BytesIO(body))
                os.chmod(path, 0o600)
                plant_anchor(path, index_sha=hashlib.sha256(index_raw).hexdigest())

            cases = {
                "drill": lambda raw: json.dumps({**json.loads(raw), "bundle_kind": "drill"}).encode("utf-8"),
                "absent": lambda raw: json.dumps({k: v for k, v in json.loads(raw).items() if k != "bundle_kind"}).encode("utf-8"),
                "unknown": lambda raw: json.dumps({**json.loads(raw), "bundle_kind": "other"}).encode("utf-8"),
            }
            for label, mutator in cases.items():
                path = Path(tmp) / ("%s.tar.gz" % label)
                build_trial_archive(path)
                rewrite_kind(path, mutator)
                err = io.StringIO()
                out = io.StringIO()
                code = br.verify_command({"archive": str(path)}, out=out, err=err)
                self.assertEqual(code, 2, label)
                self.assertEqual(json.loads(err.getvalue())["error"]["code"], "BUNDLE_KIND_MISMATCH", label)
                self.assertEqual(out.getvalue(), "", label)
                docker = FakeDocker()
                with self.assertRaises(br.BackupError) as caught_trial:
                    br.trial_restore(docker, image=PG_IMAGE, work_root=Path(tmp) / ("trial-" + label), archive=path)
                self.assertEqual(caught_trial.exception.code, "BUNDLE_KIND_MISMATCH", label)
                self.assertEqual(docker.calls, [], label)
                with self.assertRaises(br.BackupError) as caught_case:
                    test_readonly._case_backup_archive({"backup": {"archive": str(path)}}, None)
                self.assertEqual(caught_case.exception.code, "BUNDLE_KIND_MISMATCH", label)

    def test_dl46_malformed_metadata_is_a_structured_refusal(self):
        with tempfile.TemporaryDirectory() as tmp:
            listed = Path(tmp) / "listed.tar.gz"
            document = identity_document(False)
            document["databases"] = ["mega2"]
            build_trial_archive(listed, identity=document)
            err = io.StringIO()
            try:
                code = br.verify_command({"archive": str(listed)}, out=io.StringIO(), err=err)
            except (AttributeError, UnicodeDecodeError) as exc:
                self.fail("metadata escaped the structured path: %s" % exc)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "PG_IDENTITY_EMPTY")

            flagged = Path(tmp) / "flagged.tar.gz"
            bad_flags = identity_document(False)
            bad_flags["has_mst2_physical_identity_binding"] = "yes"
            bad_flags["databases"]["mega2"]["has_mst2_physical_identity_binding"] = 1
            build_trial_archive(flagged, identity=bad_flags)
            err = io.StringIO()
            code = br.verify_command({"archive": str(flagged)}, out=io.StringIO(), err=err)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "PG_IDENTITY_FIELD_MISSING")

            empty_members = Path(tmp) / "members.tar.gz"
            build_trial_archive(empty_members)

            def object_members(raw):
                payload = json.loads(raw)
                payload["members"] = {}
                return json.dumps(payload).encode("utf-8")

            with tarfile.open(empty_members, "r:gz") as archive:
                entries = [(member, archive.extractfile(member).read()) for member in archive.getmembers()]
            index_raw = None
            os.chmod(empty_members, 0o600)
            with tarfile.open(empty_members, "w:gz") as archive:
                for member, data in entries:
                    body = object_members(data) if member.name == "manifest.json" else data
                    if member.name == "manifest.json":
                        index_raw = body
                    info = tarfile.TarInfo(member.name)
                    info.mode = member.mode
                    info.mtime = 0
                    info.size = len(body)
                    archive.addfile(info, io.BytesIO(body))
            os.chmod(empty_members, 0o600)
            plant_anchor(empty_members, index_sha=hashlib.sha256(index_raw).hexdigest())
            with self.assertRaises(br.BackupError) as caught_members:
                br.verify_archive(empty_members)
            self.assertEqual(caught_members.exception.code, "ARCHIVE_INDEX_SCHEMA")

            marker = Path(tmp) / "marker.tar.gz"
            br.write_archive(marker, [
                {"name": "payload/x", "data": b"x", "mode": 0o600},
                {"name": br.VAULT_MARKER_MEMBER, "data": b"\xff", "mode": 0o600},
            ])
            docker = FakeDocker()
            with self.assertRaises(br.BackupError) as caught_marker:
                br.trial_restore(docker, image=PG_IMAGE, work_root=Path(tmp) / "trial-marker", archive=marker)
            self.assertEqual(caught_marker.exception.code, "VAULT_MARKER_UNREADABLE")
            self.assertEqual(docker.calls, [])
            err = io.StringIO()
            code = br.verify_command({"archive": str(marker)}, out=io.StringIO(), err=err)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "VAULT_MARKER_UNREADABLE")

    def test_dl46_trial_restore_refuses_a_bound_archive_and_a_missing_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            bound = Path(tmp) / "bound.tar.gz"
            build_trial_archive(bound, identity=identity_document(True))
            docker = FakeDocker()
            with self.assertRaises(br.BackupError) as caught:
                br.trial_restore(docker, image=PG_IMAGE, work_root=Path(tmp) / "trial", archive=bound)
            self.assertEqual(caught.exception.code, "TRIAL_BOUND_ARCHIVE")
            self.assertEqual(docker.calls, [])
            unmarked = Path(tmp) / "unmarked.tar.gz"
            build_trial_archive(unmarked, marker=None)
            docker = FakeDocker()
            with self.assertRaises(br.BackupError) as caught_marker:
                br.trial_restore(docker, image=PG_IMAGE, work_root=Path(tmp) / "trial2", archive=unmarked)
            self.assertEqual(caught_marker.exception.code, "VAULT_VALUE_ABSENT")
            self.assertEqual(docker.calls, [])

    def test_dl46_trial_restore_does_not_treat_daemon_errors_as_absence(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "backup.tar.gz"
            build_trial_archive(archive)
            docker = FakeDocker()
            docker.containers.add("dltest-trial-same-core")
            seen = {"inspect": 0}

            def run(argv, **kwargs):
                argv = [str(part) for part in argv]
                if argv[0] == "inspect" and seen["inspect"] == 0:
                    seen["inspect"] += 1
                    docker.calls.append(argv)
                    return (1, "", "daemon unavailable")
                if argv[:2] == ["volume", "create"]:
                    docker.calls.append(argv)
                    return (1, "", "create failed")
                return FakeDocker.run(docker, argv)

            docker.run = run
            with self.assertRaises(br.BackupError) as caught:
                br.trial_restore(docker, image=PG_IMAGE, work_root=Path(tmp) / "trial", archive=archive, token="same")
            self.assertEqual(caught.exception.code, "TRIAL_DOCKER_UNAVAILABLE")
            self.assertIn("dltest-trial-same-core", docker.containers)
            self.assertNotIn("dltest-trial-same-data", docker.volumes)
            self.assertFalse(any(call[0] == "rm" for call in docker.calls))
            self.assertFalse(any(call[:2] == ["volume", "rm"] for call in docker.calls))

    def test_dl46_trial_restore_keeps_cleanup_going_through_keyboardinterrupt_and_sigterm(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "backup.tar.gz"
            build_trial_archive(archive)
            docker = FakeDocker()
            state = {"rm": 0}

            def run(argv, **kwargs):
                argv = [str(part) for part in argv]
                if argv[0] == "rm" and state["rm"] == 0:
                    state["rm"] += 1
                    docker.calls.append(argv)
                    raise KeyboardInterrupt("during rm")
                return FakeDocker.run(docker, argv)

            docker.run = run
            with self.assertRaises(KeyboardInterrupt):
                br.trial_restore(docker, image=PG_IMAGE, work_root=Path(tmp) / "trial", archive=archive, token="stop")
            self.assertEqual(docker.containers, set())
            self.assertEqual(docker.volumes, set())
            self.assertFalse((Path(tmp) / "trial" / "dltest-trial-stop").exists())

            signaled = FakeDocker()
            flags = {"sent": False}

            def run_signal(argv, **kwargs):
                argv = [str(part) for part in argv]
                if argv[0] == "rm" and not flags["sent"]:
                    flags["sent"] = True
                    signaled.calls.append(argv)
                    os.kill(os.getpid(), signal.SIGTERM)
                    return FakeDocker.run(signaled, argv)
                return FakeDocker.run(signaled, argv)

            signaled.run = run_signal
            with self.assertRaises(SystemExit) as caught_signal:
                br.trial_restore(signaled, image=PG_IMAGE, work_root=Path(tmp) / "trial-sig", archive=archive, token="sig")
            self.assertEqual(caught_signal.exception.code, 128 + signal.SIGTERM)
            self.assertEqual(signaled.containers, set())
            self.assertEqual(signaled.volumes, set())

    def test_dl46_trial_restore_digest_sees_live_containers_and_volumes(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "backup.tar.gz"
            build_trial_archive(archive)
            root = Path(tmp) / "trial"
            root.mkdir()
            os.chmod(root, 0o755)
            docker = FakeDocker()
            docker.containers.add("mega2-core")
            docker.container_info["mega2-core"] = {"id": "live-id", "labels": {"role": "live"}}
            docker.container_ids["live-id"] = "mega2-core"
            docker.volumes.add(br.LIVE_DATA_VOLUME)
            docker.volume_info[br.LIVE_DATA_VOLUME] = {"keep": "yes"}
            result = br.trial_restore(
                docker, image=PG_IMAGE, work_root=root, archive=archive, live_services=("mega2-core",),
            )
            self.assertTrue(result["live_untouched"])
            self.assertEqual(result["live_digest_before"], result["live_digest_after"])
            self.assertIn("mega2-core", docker.containers)
            self.assertIn(br.LIVE_DATA_VOLUME, docker.volumes)
            self.assertNotIn("mega2-core", result["removed"])
            self.assertNotIn(br.LIVE_DATA_VOLUME, result["removed"])

    def test_dl46_trial_restore_reports_a_mutated_work_root_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "backup.tar.gz"
            build_trial_archive(archive)
            root = Path(tmp) / "trial"
            root.mkdir()
            os.chmod(root, 0o755)

            def probe(_container):
                os.chmod(root, 0o700)
                return 0, VAULT_STATE

            docker = FakeDocker()
            with self.assertRaises(br.BackupError) as caught:
                br.trial_restore(docker, image=PG_IMAGE, work_root=root, archive=archive, vault_probe=probe)
            self.assertEqual(caught.exception.code, "TRIAL_CLEANUP_FAILED")
            self.assertIn("work-root-mode", str(caught.exception))

    def test_dl46_container_name_collision_is_not_cleaned_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "backup.tar.gz"
            build_trial_archive(archive)
            docker = FakeDocker()
            docker.containers.add("dltest-trial-same-core")
            with self.assertRaises(br.BackupError) as caught:
                br.trial_restore(docker, image=PG_IMAGE, work_root=Path(tmp) / "trial", archive=archive, token="same")
            self.assertEqual(caught.exception.code, "TRIAL_NAME_COLLISION")
            self.assertIn("dltest-trial-same-core", docker.containers)
            self.assertFalse(any(call[0] == "rm" for call in docker.calls))

    def test_dl46_chunk_and_extension_headers_are_bounded_before_allocation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "backup.tar.gz"
            build_archive(path)
            with self.assertRaises(br.BackupError) as caught_chunk:
                br.verify_archive(path, chunk=-1)
            self.assertEqual(caught_chunk.exception.code, "ARCHIVE_CHUNK_INVALID")
            bomb = Path(tmp) / "pax.tar.gz"
            build_archive(bomb)
            with tarfile.open(bomb, "r:gz") as archive:
                entries = [(member, archive.extractfile(member).read()) for member in archive.getmembers()]
            os.chmod(bomb, 0o600)
            with tarfile.open(bomb, "w:gz", format=tarfile.PAX_FORMAT) as archive:
                for index, (member, data) in enumerate(entries):
                    info = tarfile.TarInfo(member.name)
                    info.mode = member.mode
                    info.mtime = 0
                    info.size = len(data)
                    if index == 1:
                        info.pax_headers = {"comment": "a" * (40 * 1024 * 1024)}
                    archive.addfile(info, io.BytesIO(data))
            os.chmod(bomb, 0o600)
            # The rewritten archive no longer matches the old sidecar; plant one
            # that covers the new bytes so the refusal is the header bound.
            index_sha = None
            with tarfile.open(bomb, "r:gz") as archive:
                for member in archive:
                    if member.name == "manifest.json":
                        index_sha = hashlib.sha256(archive.extractfile(member).read()).hexdigest()
                        break
            plant_anchor(bomb, index_sha=index_sha)
            report = shipped_verify(bomb)
            self.assertEqual(report["code"], "ARCHIVE_EXTENSION_TOO_LARGE")
            self.assertLess(report["rss"], br.STREAM_MEMORY_LIMIT)

    def test_dl46_collector_output_classifies_as_archive_integrity_only(self):
        class Handle:
            def __init__(self, database, oid, bound):
                self.database = database
                self.oid = oid
                self.bound = bound

            def query(self, sql, params=()):
                if sql == br.PG_CONTROL_SQL:
                    return [{"system_identifier": "7000000000000000001"}]
                if sql == br.PG_CURRENT_DATABASE_SQL:
                    return [{"datname": self.database}]
                if sql == br.PG_DATABASE_OID_SQL:
                    return [{"oid": self.oid}]
                if sql == br.PG_RELATION_SCHEMA_SQL:
                    if not self.bound:
                        return []
                    if params == ("mst2_metadata_namespace",):
                        return [{"schema_name": "mega2"}]
                    if params == ("mst2_metadata_family_identity",):
                        return [{"schema_name": "mst2q_ns"}]
                    return []
                if sql == br.PG_NAMESPACE_SQL % '"mega2"':
                    return [{
                        "database_name": self.database,
                        "database_oid": self.oid,
                        "core_schema_oid": 2200,
                        "storage_uuid": "store",
                        "metadata_schema": "mst2q_ns",
                        "graph_domain": "qualified-v1",
                        "namespace_uuid": "ns",
                    }]
                if sql == br.PG_FAMILY_SQL % '"mst2q_ns"':
                    return [{
                        "namespace_uuid": "ns",
                        "storage_uuid": "store",
                        "core_schema_oid": 2200,
                        "metadata_schema_oid": 2300,
                    }]
                return []

        mega2 = Handle("mega2", 101, True)
        document = br.collect_pg_physical_identity(mega2, ["mega2"], connect=lambda name: mega2)
        self.assertTrue(document["has_mst2_physical_identity_binding"])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "collected.tar.gz"
            build_archive(path, identity=document)
            out = io.StringIO()
            self.assertEqual(br.verify_command({"archive": str(path)}, out=out, err=io.StringIO()), 0)
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["classification"], "ARCHIVE_INTEGRITY_ONLY")
            self.assertFalse(payload["rollback_proven"])

    def test_dl46_nested_sidecar_and_fractional_size_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "backup.tar.gz"
            build_archive(path)
            nested = ("[" * 2000) + ("]" * 2000)
            anchor = br.archive_anchor_path(path)
            anchor.write_text(nested, encoding="utf-8")
            os.chmod(anchor, 0o600)
            err = io.StringIO()
            self.assertEqual(br.verify_command({"archive": str(path)}, out=io.StringIO(), err=err), 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "ARCHIVE_ANCHOR_UNREADABLE")

            fractional = Path(tmp) / "fraction.tar.gz"
            payload = b"x"
            index = {
                "schema": br.ARCHIVE_SCHEMA,
                "bundle_kind": "backup",
                "members": [{
                    "name": "payload/x",
                    "size": 1.5,
                    "sha256": hashlib.sha256(payload).hexdigest(),
                    "mode": 0o600,
                }],
            }
            raw = json.dumps(index).encode("utf-8")
            with tarfile.open(fractional, "w:gz") as archive:
                header = tarfile.TarInfo("manifest.json")
                header.size = len(raw)
                header.mode = 0o600
                header.mtime = 0
                archive.addfile(header, io.BytesIO(raw))
                info = tarfile.TarInfo("payload/x")
                info.size = 1
                info.mode = 0o600
                info.mtime = 0
                archive.addfile(info, io.BytesIO(payload))
            os.chmod(fractional, 0o600)
            plant_anchor(fractional, index_sha=hashlib.sha256(raw).hexdigest())
            with self.assertRaises(br.BackupError) as caught:
                br.verify_archive(fractional)
            self.assertEqual(caught.exception.code, "ARCHIVE_MEMBER_MISMATCH")

    def test_dl46_writer_refuses_an_index_the_verifier_would_reject(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "many.tar.gz"
            members = []
            for index in range(50000):
                members.append({"name": "payload/object-%05d-with-a-longer-name" % index, "data": b"x", "mode": 0o600})
            with self.assertRaises(br.BackupError) as caught:
                br.write_archive(path, members)
            self.assertEqual(caught.exception.code, "ARCHIVE_INDEX_TOO_LARGE")
            self.assertFalse(path.exists())
            self.assertFalse(br.archive_anchor_path(path).exists())

    def test_dl46_keyboardinterrupt_during_sidecar_publish_restores_the_pair(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mega2-backup.tar.gz"
            build_archive(path)
            original = path.read_bytes()
            original_anchor = br.archive_anchor_path(path).read_bytes()
            real_replace = os.replace

            def interrupt_anchor(src, dst):
                base = os.path.basename(src)
                if base.endswith(".anchor") and not base.endswith(".prev-anchor") and str(dst).endswith(".sha256"):
                    raise KeyboardInterrupt("sidecar publish interrupted")
                return real_replace(src, dst)

            os.replace = interrupt_anchor
            try:
                with self.assertRaises(KeyboardInterrupt):
                    build_archive(path, payloads=("changed",))
            finally:
                os.replace = real_replace
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(br.archive_anchor_path(path).read_bytes(), original_anchor)

    def test_dl46_trial_cleans_resources_created_before_a_failed_or_interrupted_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "backup.tar.gz"
            build_trial_archive(archive)

            created = FakeDocker(run_rc=127)
            with self.assertRaises(br.BackupError) as caught:
                br.trial_restore(created, image=PG_IMAGE, work_root=Path(tmp) / "trial-fail", archive=archive, token="fail")
            self.assertEqual(caught.exception.code, "TRIAL_START_FAILED")
            self.assertEqual(created.containers, set())
            self.assertEqual(created.volumes, set())

            interrupted = FakeDocker()
            original = interrupted.run

            def boom(argv, **kwargs):
                result = original(argv, **kwargs)
                if argv and argv[0] == "run":
                    raise KeyboardInterrupt("after run")
                return result

            interrupted.run = boom
            with self.assertRaises(KeyboardInterrupt):
                br.trial_restore(interrupted, image=PG_IMAGE, work_root=Path(tmp) / "trial-int", archive=archive, token="intr")
            self.assertEqual(interrupted.containers, set())
            self.assertEqual(interrupted.volumes, set())

            volume_interrupt = FakeDocker()
            original_volume = volume_interrupt.run

            def boom_volume(argv, **kwargs):
                result = original_volume(argv)
                if argv[:2] == ["volume", "create"]:
                    raise KeyboardInterrupt("after volume")
                return result

            volume_interrupt.run = boom_volume
            with self.assertRaises(KeyboardInterrupt):
                br.trial_restore(volume_interrupt, image=PG_IMAGE, work_root=Path(tmp) / "trial-vol", archive=archive, token="vol")
            self.assertEqual(volume_interrupt.volumes, set())
            self.assertEqual(volume_interrupt.containers, set())

    def test_dl46_trial_uses_the_verified_id_and_refuses_live_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "backup.tar.gz"
            build_trial_archive(archive)
            docker = FakeDocker()
            original = docker.run
            state = {"inspected": False}

            def remap(argv, **kwargs):
                result = original(argv, **kwargs)
                if argv and argv[0] == "inspect" and result[0] == 0 and not state["inspected"]:
                    state["inspected"] = True
                    # The name now points at a different container; the id stays.
                    docker.containers.add("replacement")
                    docker.container_info["replacement"] = {"id": "cid-replacement", "labels": {}}
                    docker.container_ids["cid-replacement"] = "replacement"
                return result

            docker.run = remap
            result = br.trial_restore(docker, image=PG_IMAGE, work_root=Path(tmp) / "trial", archive=archive, token="id")
            self.assertTrue(result["vault_readable"])
            loads = [call for call in docker.calls if call[:2] == ["exec", "-i"]]
            self.assertTrue(loads[0][2].startswith("cid-"))
            self.assertNotEqual(loads[0][2], "cid-replacement")

            drifted = FakeDocker()
            drifted.volumes.add(br.LIVE_DATA_VOLUME)
            drifted.volume_info[br.LIVE_DATA_VOLUME] = {"keep": "yes"}

            def probe(_container):
                drifted.volume_info[br.LIVE_DATA_VOLUME] = {"keep": "no"}
                return 0, VAULT_STATE

            with self.assertRaises(br.BackupError) as caught:
                br.trial_restore(
                    drifted, image=PG_IMAGE, work_root=Path(tmp) / "trial-drift", archive=archive,
                    vault_probe=probe, live_services=(),
                )
            self.assertEqual(caught.exception.code, "TRIAL_LIVE_CHANGED")
            self.assertIn(br.LIVE_DATA_VOLUME, drifted.volumes)

    def test_dl46_foreign_trial_label_is_not_deleted(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "backup.tar.gz"
            build_trial_archive(archive)
            docker = FakeDocker()
            original = docker.run

            def steal(argv, **kwargs):
                result = original(argv, **kwargs)
                if argv[:2] == ["volume", "create"]:
                    name = argv[-1]
                    docker.volume_info[name] = {br.TRIAL_RUN_LABEL: "someone-else"}
                return result

            docker.run = steal
            with self.assertRaises(br.BackupError) as caught:
                br.trial_restore(docker, image=PG_IMAGE, work_root=Path(tmp) / "trial", archive=archive, token="own")
            self.assertIn(caught.exception.code, ("TRIAL_NAME_COLLISION", "TRIAL_CLEANUP_FAILED"))
            self.assertIn("dltest-trial-own-data", docker.volumes)
            self.assertFalse(any(call[:2] == ["volume", "rm"] for call in docker.calls))

    def test_dl46_sigterm_during_the_probe_cleans_the_trial(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "backup.tar.gz"
            build_trial_archive(archive)
            ready = Path(tmp) / "ready"
            script = (
                "import os, signal, sys, time\n"
                "from pathlib import Path\n"
                "sys.path.insert(0, %r)\n"
                "from deploy_local.py import backup_restore as br\n"
                "sys.path.insert(0, %r)\n"
                "import test_backup_verify as tv\n"
                "docker = tv.FakeDocker()\n"
                "def probe(_container):\n"
                "    Path(%r).write_text('ready')\n"
                "    time.sleep(1.5)\n"
                "    return 0, tv.VAULT_STATE\n"
                "try:\n"
                "    br.trial_restore(docker, image=tv.PG_IMAGE, work_root=%r, archive=%r, vault_probe=probe, token='sigprobe')\n"
                "except BaseException:\n"
                "    pass\n"
                "print(len(docker.containers), len(docker.volumes))\n"
            ) % (
                str(Path(__file__).resolve().parents[1]),
                str(Path(__file__).resolve().parent),
                str(ready),
                str(Path(tmp) / "trial"),
                str(archive),
            )
            env = os.environ.copy()
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            proc = subprocess.Popen(
                [sys.executable, "-I", "-B", "-c", script],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            deadline = __import__("time").time() + 10
            while not ready.exists() and __import__("time").time() < deadline:
                __import__("time").sleep(0.05)
            self.assertTrue(ready.exists(), "probe did not start")
            proc.send_signal(signal.SIGTERM)
            stdout, stderr = proc.communicate(timeout=15)
            self.assertEqual(stdout.strip(), "0 0", stdout + stderr)
            self.assertFalse((Path(tmp) / "trial" / "dltest-trial-sigprobe").exists())


    def test_dl46_shipped_stream_verify_is_the_rss_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "backup.tar.gz"
            build_archive(path)
            report = shipped_verify(path)
            self.assertEqual(report["code"], "OK")
            self.assertTrue(report["ok"])
            self.assertLess(report["rss"], br.STREAM_MEMORY_LIMIT)
            self.assertEqual(report["members"], 4)
            script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
            self.assertTrue(script.is_file())
            self.assertEqual(stat.S_IMODE(script.stat().st_mode), 0o755)

    def test_dl46_truncated_gzip_trailer_is_refused_after_sidecar_refresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "backup.tar.gz"
            build_archive(path)
            raw = path.read_bytes()
            self.assertGreater(len(raw), 8)
            path.write_bytes(raw[:-8])
            os.chmod(path, 0o600)
            refresh_anchor(path)
            with self.assertRaises(br.BackupError) as caught:
                br.verify_archive(path)
            self.assertEqual(caught.exception.code, "ARCHIVE_CORRUPT")
            report = shipped_verify(path)
            self.assertEqual(report["code"], "ARCHIVE_CORRUPT")
            self.assertLess(report["rss"], br.STREAM_MEMORY_LIMIT)

    def test_dl46_recovery_leaves_an_unrelated_partial_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.tar.gz"
            sentinel = Path(tmp) / ".a.tar.gz.notes.partial"
            sentinel.write_text("keep\n", encoding="utf-8")
            build_archive(path)
            self.assertTrue(sentinel.is_file())
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep\n")
            self.assertTrue(br.verify_archive(path)["ok"])

    def test_dl46_fresh_verifier_keeps_absolute_rss_under_32mib(self):
        with tempfile.TemporaryDirectory() as tmp:
            many = Path(tmp) / "many.tar.gz"
            members = [{"name": "payload/object-%05d" % index, "data": b"x", "mode": 0o600} for index in range(18000)]
            members.append({"name": "payload/blob.bin", "data": b"\x00" * (2 * 1024 * 1024), "mode": 0o600})
            br.write_archive(many, members)
            many_report = shipped_verify(many)
            self.assertEqual(many_report["code"], "OK")
            self.assertTrue(many_report["ok"])
            self.assertEqual(many_report["members"], 18001)
            self.assertLess(many_report["rss"], br.STREAM_MEMORY_LIMIT)

            near = Path(tmp) / "near.tar.gz"
            payload = b"p" * (2 * 1024 * 1024)
            index = {
                "schema": br.ARCHIVE_SCHEMA,
                "bundle_kind": "backup",
                "created_at": "2026-12-17T00:00:00Z",
                "members": [{
                    "name": "payload/blob.bin",
                    "size": len(payload),
                    "sha256": hashlib.sha256(payload).hexdigest(),
                    "mode": 0o600,
                    "classification": "payload",
                }],
                "extra": {"note": "n" * (1500 * 1024)},
            }
            raw = (json.dumps(index, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")
            self.assertLess(len(raw), br.ARCHIVE_INDEX_LIMIT)
            with tarfile.open(near, "w:gz") as archive:
                header = tarfile.TarInfo("manifest.json")
                header.size = len(raw)
                header.mode = 0o600
                header.mtime = 0
                archive.addfile(header, io.BytesIO(raw))
                info = tarfile.TarInfo("payload/blob.bin")
                info.size = len(payload)
                info.mode = 0o600
                info.mtime = 0
                archive.addfile(info, io.BytesIO(payload))
            os.chmod(near, 0o600)
            plant_anchor(near, index_sha=hashlib.sha256(raw).hexdigest())
            near_report = shipped_verify(near)
            self.assertEqual(near_report["code"], "OK")
            self.assertTrue(near_report["ok"])
            self.assertLess(near_report["rss"], br.STREAM_MEMORY_LIMIT)

    def test_dl46_writer_and_verifier_share_expansion_and_string_commas(self):
        with tempfile.TemporaryDirectory() as tmp:
            accepted = Path(tmp) / "commas.tar.gz"
            br.write_archive(
                accepted,
                [{"name": "payload/x", "data": "x", "mode": 0o600}],
                extra={"note": "," * 180000},
            )
            record = br.verify_archive(accepted)
            self.assertTrue(record["ok"])
            refused = Path(tmp) / "expand.tar.gz"
            with self.assertRaises(br.BackupError) as caught:
                br.write_archive(
                    refused,
                    [{"name": "payload/x", "data": "x", "mode": 0o600}],
                    extra={"a": [{} for _ in range(1000000)]},
                )
            self.assertEqual(caught.exception.code, "ARCHIVE_METADATA_EXPANSION")
            self.assertFalse(refused.exists())
            ordinary = Path(tmp) / "ordinary.tar.gz"
            members = [{"name": "payload/object-%05d" % index, "data": b"x", "mode": 0o600} for index in range(20000)]
            br.write_archive(ordinary, members)
            verified = br.verify_archive(ordinary)
            self.assertTrue(verified["ok"])
            self.assertEqual(verified["member_count"], 20000)

    def test_dl46_pax_fraction_and_overflow_are_structured_refusals(self):
        with tempfile.TemporaryDirectory() as tmp:
            fractional = Path(tmp) / "frac.tar.gz"
            build_archive(fractional)
            rewrite_pax(fractional, {"mtime": "0.5"})
            err = io.StringIO()
            try:
                code = br.verify_command({"archive": str(fractional)}, out=io.StringIO(), err=err)
            except OverflowError as exc:
                self.fail("PAX fraction escaped structured refusal: %s" % exc)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "ARCHIVE_CORRUPT")

            overflow = Path(tmp) / "overflow.tar.gz"
            build_archive(overflow)
            rewrite_pax(overflow, {"mtime": "1e999"})
            err = io.StringIO()
            try:
                code = br.verify_command({"archive": str(overflow)}, out=io.StringIO(), err=err)
            except OverflowError as exc:
                self.fail("PAX overflow escaped structured refusal: %s" % exc)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "ARCHIVE_CORRUPT")

            infinite = Path(tmp) / "inf.tar.gz"
            build_archive(infinite)
            rewrite_pax(infinite, {"mtime": "inf"})
            err = io.StringIO()
            try:
                code = br.verify_command({"archive": str(infinite)}, out=io.StringIO(), err=err)
            except OverflowError as exc:
                self.fail("PAX inf escaped structured refusal: %s" % exc)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "ARCHIVE_CORRUPT")

    def test_dl46_missing_duplicate_and_checksum_members_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.tar.gz"
            build_archive(missing)
            with tarfile.open(missing, "r:gz") as archive:
                entries = [(member, archive.extractfile(member).read()) for member in archive.getmembers()]
            os.chmod(missing, 0o600)
            with tarfile.open(missing, "w:gz") as archive:
                for member, data in entries:
                    if member.name == "payload/data/0.txt":
                        continue
                    archive.addfile(member, io.BytesIO(data))
            os.chmod(missing, 0o600)
            refresh_anchor(missing)
            with self.assertRaises(br.BackupError) as caught_missing:
                br.verify_archive(missing)
            self.assertEqual(caught_missing.exception.code, "ARCHIVE_MEMBER_MISMATCH")

            duplicate = Path(tmp) / "duplicate.tar.gz"
            build_archive(duplicate)
            with tarfile.open(duplicate, "r:gz") as archive:
                entries = [(member, archive.extractfile(member).read()) for member in archive.getmembers()]
            os.chmod(duplicate, 0o600)
            with tarfile.open(duplicate, "w:gz") as archive:
                for member, data in entries:
                    archive.addfile(member, io.BytesIO(data))
                    if member.name == "payload/data/0.txt":
                        archive.addfile(member, io.BytesIO(data))
            os.chmod(duplicate, 0o600)
            refresh_anchor(duplicate)
            with self.assertRaises(br.BackupError) as caught_dup:
                br.verify_archive(duplicate)
            self.assertEqual(caught_dup.exception.code, "ARCHIVE_MEMBER_MISMATCH")

            checksum = Path(tmp) / "checksum.tar.gz"
            build_archive(checksum)
            index_sha = None
            with tarfile.open(checksum, "r:gz") as archive:
                for member in archive:
                    if member.name == "manifest.json":
                        index_sha = hashlib.sha256(archive.extractfile(member).read()).hexdigest()
                        break
            plain = bytearray(gzip.decompress(checksum.read_bytes()))
            plain[148] ^= 0x01
            checksum.write_bytes(gzip.compress(bytes(plain), mtime=0))
            os.chmod(checksum, 0o600)
            plant_anchor(checksum, index_sha=index_sha)
            with self.assertRaises(br.BackupError) as caught_sum:
                br.verify_archive(checksum)
            self.assertEqual(caught_sum.exception.code, "ARCHIVE_CORRUPT")

    def test_dl46_interrupt_after_each_publication_rename_restores_the_pair(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mega2-backup.tar.gz"
            build_archive(path)
            original = path.read_bytes()
            original_anchor = br.archive_anchor_path(path).read_bytes()
            real_replace = os.replace
            points = (
                lambda src, dst: os.fspath(src) == os.fspath(path) and str(dst).endswith(".prev"),
                lambda src, dst: str(src).endswith(".partial") and os.fspath(dst) == os.fspath(path),
                lambda src, dst: str(src).endswith(".sha256") and str(dst).endswith(".prev-anchor"),
                lambda src, dst: str(src).endswith(".anchor") and str(dst).endswith(".sha256"),
            )
            for match in points:
                fired = {"done": False}

                def interrupt_after(src, dst, match=match, fired=fired):
                    result = real_replace(src, dst)
                    if not fired["done"] and match(src, dst):
                        fired["done"] = True
                        raise KeyboardInterrupt("after rename")
                    return result

                os.replace = interrupt_after
                try:
                    with self.assertRaises(KeyboardInterrupt):
                        build_archive(path, payloads=("changed",))
                finally:
                    os.replace = real_replace
                self.assertTrue(fired["done"])
                self.assertEqual(path.read_bytes(), original)
                self.assertEqual(br.archive_anchor_path(path).read_bytes(), original_anchor)
                self.assertEqual(
                    sorted(item.name for item in Path(tmp).iterdir()),
                    [path.name, path.name + ".sha256"],
                )

    def test_dl46_leftover_prev_pair_is_recovered_before_the_next_publish(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mega2-backup.tar.gz"
            build_archive(path)
            original = path.read_bytes()
            original_anchor = br.archive_anchor_path(path).read_bytes()
            nonce = "0123456789abcdef"
            saved = Path(tmp) / (".%s.%s.prev" % (path.name, nonce))
            saved_anchor = Path(tmp) / (".%s.%s.prev-anchor" % (path.name, nonce))
            os.replace(path, saved)
            os.replace(br.archive_anchor_path(path), saved_anchor)
            self.assertFalse(path.exists())
            build_archive(path, payloads=("changed",))
            self.assertTrue(path.is_file())
            self.assertTrue(br.archive_anchor_path(path).is_file())
            self.assertNotEqual(path.read_bytes(), original)
            self.assertNotEqual(br.archive_anchor_path(path).read_bytes(), original_anchor)
            self.assertTrue(br.verify_archive(path)["ok"])
            leftovers = [item.name for item in Path(tmp).iterdir() if item.name.startswith(".")]
            self.assertEqual(leftovers, [])

    def test_dl46_publish_staged_archive_requires_a_verified_pair_and_unwinds(self):
        with tempfile.TemporaryDirectory() as tmp:
            staged = Path(tmp) / "stage.tar.gz"
            build_archive(staged)
            dest_dir = Path(tmp) / "out"
            dest_dir.mkdir()
            dest = dest_dir / "final.tar.gz"
            br.archive_anchor_path(staged).write_text("{}\n", encoding="utf-8")
            os.chmod(br.archive_anchor_path(staged), 0o600)
            with self.assertRaises(br.BackupError) as caught:
                br.publish_staged_archive(staged, dest)
            self.assertEqual(caught.exception.code, "ARCHIVE_ANCHOR_SCHEMA")
            self.assertTrue(staged.exists())
            self.assertFalse(dest.exists())
            self.assertFalse(br.archive_anchor_path(dest).exists())

            staged2 = Path(tmp) / "stage2.tar.gz"
            build_archive(staged2)
            dest2 = dest_dir / "final2.tar.gz"
            real_link = os.link

            def fail_sidecar(src, dst):
                if str(dst).endswith("final2.tar.gz.sha256"):
                    raise OSError(errno.ENOSPC, "no space left on device")
                return real_link(src, dst)

            os.link = fail_sidecar
            try:
                with self.assertRaises(OSError):
                    br.publish_staged_archive(staged2, dest2)
            finally:
                os.link = real_link
            self.assertFalse(dest2.exists())
            self.assertFalse(br.archive_anchor_path(dest2).exists())
            self.assertTrue(staged2.exists())
            self.assertTrue(br.archive_anchor_path(staged2).exists())

            staged3 = Path(tmp) / "stage3.tar.gz"
            build_archive(staged3)
            dest3 = dest_dir / "final3.tar.gz"
            published = br.publish_staged_archive(staged3, dest3)
            self.assertEqual(Path(published), dest3)
            self.assertTrue(br.verify_archive(dest3)["ok"])
            self.assertFalse(staged3.exists())

    def test_dl46_default_export_members_enter_the_unbound_trial(self):
        with tempfile.TemporaryDirectory() as tmp:
            bind = Path(tmp) / "bind"
            runtime = Path(tmp) / "runtime"
            bind.mkdir()
            runtime.mkdir()
            (bind / "note.txt").write_text("bind", encoding="utf-8")
            (runtime / "config.toml").write_text("mode = 'trial'\n", encoding="utf-8")
            (runtime / "vault").mkdir()
            (runtime / "vault" / "core_key.json").write_text(CORE_KEY, encoding="utf-8")
            dump = Path(tmp) / "mega2.dump"
            dump.write_text(vault_dump(), encoding="utf-8")
            identity = Path(tmp) / "identity.json"
            identity.write_text(json.dumps(identity_document(False)), encoding="utf-8")
            members = br.default_export_members(
                bind, runtime, ["mega2"], identity, dump_paths={"mega2": dump}, vault_state=VAULT_STATE,
            )
            names = [item["name"] for item in members]
            self.assertIn(br.VAULT_MARKER_MEMBER, names)
            marker = [item for item in members if item["name"] == br.VAULT_MARKER_MEMBER][0]
            self.assertEqual(marker["data"], VAULT_STATE)
            archive = Path(tmp) / "formal.tar.gz"
            br.write_archive(archive, members)
            verified = br.verify_archive(archive)
            self.assertEqual(verified["vault_marker"], VAULT_STATE)
            root = Path(tmp) / "trial"
            root.mkdir()
            os.chmod(root, 0o755)
            docker = FakeDocker()
            result = br.trial_restore(docker, image=PG_IMAGE, work_root=root, archive=archive)
            self.assertTrue(result["vault_readable"])
            self.assertEqual(result["vault_value"], VAULT_STATE)
            self.assertTrue(result["live_untouched"])
            self.assertEqual(docker.containers, set())
            self.assertEqual(docker.volumes, set())

    def test_dl46_trial_refuses_vault_mismatch_mount_mismatch_and_live_container_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "backup.tar.gz"
            build_trial_archive(archive)
            mismatched = FakeDocker(probe_out="not-the-marker")
            with self.assertRaises(br.BackupError) as caught_vault:
                br.trial_restore(mismatched, image=PG_IMAGE, work_root=Path(tmp) / "trial-vault", archive=archive)
            self.assertEqual(caught_vault.exception.code, "VAULT_UNREADABLE")
            self.assertEqual(mismatched.containers, set())
            self.assertEqual(mismatched.volumes, set())

            mounted = FakeDocker()
            original = mounted.run

            def wrong_mount(argv, **kwargs):
                result = original(argv, **kwargs)
                if argv and argv[0] == "inspect" and result[0] == 0:
                    docs = json.loads(result[1])
                    docs[0]["Mounts"] = [{
                        "Type": "volume",
                        "Name": "other-volume",
                        "Source": "other-volume",
                        "Destination": "/var/lib/mega2",
                    }]
                    return 0, json.dumps(docs), ""
                return result

            mounted.run = wrong_mount
            with self.assertRaises(br.BackupError) as caught_mount:
                br.trial_restore(mounted, image=PG_IMAGE, work_root=Path(tmp) / "trial-mount", archive=archive, token="mount")
            self.assertEqual(caught_mount.exception.code, "TRIAL_MOUNT_MISMATCH")
            self.assertEqual(mounted.containers, set())
            self.assertEqual(mounted.volumes, set())

            drifted = FakeDocker()
            drifted.containers.add("mega2-core")
            drifted.container_info["mega2-core"] = {"id": "live-id", "labels": {"role": "live"}}
            drifted.container_ids["live-id"] = "mega2-core"
            drifted.volumes.add(br.LIVE_DATA_VOLUME)
            drifted.volume_info[br.LIVE_DATA_VOLUME] = {"keep": "yes"}

            def mutate(_container):
                drifted.container_info["mega2-core"] = {"id": "changed-id", "labels": {"role": "live"}}
                drifted.container_ids["changed-id"] = "mega2-core"
                return 0, VAULT_STATE

            with self.assertRaises(br.BackupError) as caught_live:
                br.trial_restore(
                    drifted, image=PG_IMAGE, work_root=Path(tmp) / "trial-live", archive=archive,
                    vault_probe=mutate, live_services=("mega2-core",),
                )
            self.assertEqual(caught_live.exception.code, "TRIAL_LIVE_CHANGED")
            self.assertIn("mega2-core", drifted.containers)
            self.assertIn(br.LIVE_DATA_VOLUME, drifted.volumes)

    def test_dl46_sighup_during_the_probe_cleans_the_trial(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "backup.tar.gz"
            build_trial_archive(archive)
            ready = Path(tmp) / "ready-hup"
            script = (
                "import os, signal, sys, time\n"
                "from pathlib import Path\n"
                "sys.path.insert(0, %r)\n"
                "from deploy_local.py import backup_restore as br\n"
                "sys.path.insert(0, %r)\n"
                "import test_backup_verify as tv\n"
                "docker = tv.FakeDocker()\n"
                "def probe(_container):\n"
                "    Path(%r).write_text('ready')\n"
                "    time.sleep(1.5)\n"
                "    return 0, tv.VAULT_STATE\n"
                "try:\n"
                "    br.trial_restore(docker, image=tv.PG_IMAGE, work_root=%r, archive=%r, vault_probe=probe, token='hupprobe')\n"
                "except BaseException:\n"
                "    pass\n"
                "print(len(docker.containers), len(docker.volumes))\n"
            ) % (
                str(Path(__file__).resolve().parents[1]),
                str(Path(__file__).resolve().parent),
                str(ready),
                str(Path(tmp) / "trial"),
                str(archive),
            )
            env = os.environ.copy()
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            proc = subprocess.Popen(
                [sys.executable, "-I", "-B", "-c", script],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            deadline = __import__("time").time() + 10
            while not ready.exists() and __import__("time").time() < deadline:
                __import__("time").sleep(0.05)
            self.assertTrue(ready.exists(), "probe did not start")
            proc.send_signal(signal.SIGHUP)
            stdout, stderr = proc.communicate(timeout=15)
            self.assertEqual(stdout.strip(), "0 0", stdout + stderr)
            self.assertFalse((Path(tmp) / "trial" / "dltest-trial-hupprobe").exists())

    def test_dl46_trial_refuses_a_live_bind_beside_the_trial_volume_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "backup.tar.gz"
            build_trial_archive(archive)
            mounted = FakeDocker()
            original = mounted.run

            def mixed_mount(argv, **kwargs):
                result = original(argv, **kwargs)
                if argv and argv[0] == "inspect" and result[0] == 0:
                    docs = json.loads(result[1])
                    volume = mounted.container_volume.get(mounted._resolve_container(argv[-1]))
                    docs[0]["Mounts"] = [
                        {"Type": "volume", "Name": volume, "Source": volume, "Destination": "/unused"},
                        {"Type": "bind", "Source": "/srv/live", "Destination": "/var/lib/mega2", "RW": True},
                    ]
                    return 0, json.dumps(docs), ""
                return result

            mounted.run = mixed_mount
            with self.assertRaises(br.BackupError) as caught:
                br.trial_restore(mounted, image=PG_IMAGE, work_root=Path(tmp) / "trial-mixed", archive=archive, token="mixed")
            self.assertEqual(caught.exception.code, "TRIAL_MOUNT_MISMATCH")
            self.assertEqual(mounted.containers, set())
            self.assertEqual(mounted.volumes, set())
            self.assertFalse(any(call[:3] == ["exec", call[1], "vault"] for call in mounted.calls if call and call[0] == "exec"))

    def test_dl46_trial_resolves_live_containers_when_the_caller_omits_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "backup.tar.gz"
            build_trial_archive(archive)
            docker = FakeDocker()
            docker.containers.add("mega2-core")
            docker.container_info["mega2-core"] = {"id": "live-id", "labels": {"role": "live"}}
            docker.container_ids["live-id"] = "mega2-core"
            docker.volumes.add(br.LIVE_DATA_VOLUME)
            docker.volume_info[br.LIVE_DATA_VOLUME] = {"keep": "yes"}
            result = br.trial_restore(docker, image=PG_IMAGE, work_root=Path(tmp) / "trial-live-default", archive=archive)
            self.assertTrue(result["live_untouched"])
            self.assertTrue(any(call and call[0] == "ps" for call in docker.calls))
            self.assertIn("mega2-core", docker.containers)
            self.assertIn(br.LIVE_DATA_VOLUME, docker.volumes)

    def test_dl46_public_backup_verify_cli_stays_closed_on_deploy_local(self):
        script = Path(__file__).resolve().parents[2] / "deploy-local.sh"
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        proc = subprocess.run(
            [str(script), "--non-interactive", "backup", "verify", "/nonexistent.tar.gz"],
            check=False, capture_output=True, text=True, env=env,
        )
        blob = proc.stdout + proc.stderr
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("BACKUP_ARCHIVE_MISSING", blob)
        self.assertNotIn("BACKUP_VERIFY_NOT_YET_ENABLED", blob)
        self.assertEqual(proc.returncode, 2)

