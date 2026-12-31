"""DL-121: promotable staging isolation and staged-abort recovery."""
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
from deploy_local.py import backup_restore as br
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
            if ref in self.tags:
                return 0, json.dumps([{"Id": self.tags[ref]}]), ""
            if ref in self.images:
                return 0, json.dumps([{"Id": ref}]), ""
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
                for name in names:
                    if name in self.containers:
                        doc = self.containers[name]
                        doc["Id"] = "recreated-" + name
                        state = doc["State"]
                        if "--no-start" in argv:
                            state["Running"] = False
                            state["Status"] = "exited"
                        else:
                            state["Running"] = True
                            state["Status"] = "running"
            if "ps" in argv:
                return 0, "\n".join(sorted(self.running_services)), ""
            if "down" in argv:
                self.running_services.clear()
            return 0, "", ""
        if command in ("volume", "rm", "run", "exec"):
            return 0, "", ""
        return 1, "", "unsupported command: %s" % command


class FakePg:
    """Answers by SQL substring and records every statement."""

    def __init__(self, answers=None, default=()):
        self.answers = list(answers or [])
        self.default = list(default)
        self.queries = []
        self.executed = []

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


STAGE_LOCK = {
    "apply_order": ["project", "mega2"],
    "mechanism": "revoke_connect",
    "preimage": {
        "project": {"datacl": None, "public_connect": True},
        "mega2": {"datacl": "{=c/mega2}", "public_connect": False},
    },
    "revoked": True,
}


def staging_fence(docker, authority_root, tx_id):
    fence = br.restore_fence_document(
        tx_id,
        [
            container_doc("mega2", image_id="sha256:mega2"),
            container_doc("rustfs", image_id="sha256:rustfs"),
        ],
        STAGE_LOCK,
        expected_services=["mega2", "rustfs", "megaui-next"],
    )
    br.tag_restore_containers(docker, fence, tx_id)
    br.write_restore_rollback_compose(authority_root, fence, tx_id)
    br.open_restore_fence_state(authority_root, fence)
    return fence


def staging_archive(path, *, authority=None, files=None):
    files = files if files is not None else {
        "db/pgdata.bin": (b"pgdata-bytes", 0o400),
        "blobs/blob.bin": (b"blob-bytes", 0o400),
    }
    members = [{
        "name": "provenance/" + br.AUTHORITY_ARTIFACT,
        "data": json.dumps(authority or {"schema": "mega2.authority.v1", "generation": 3}, sort_keys=True).encode("utf-8"),
        "mode": 0o400,
        "classification": br.PROVENANCE_ONLY,
    }]
    for rel, (data, mode) in sorted(files.items()):
        members.append({"name": "runtime/var-lib-mega2/" + rel, "data": data, "mode": mode})
    return raw_archive(path, members)


class PromotableStagingTests(unittest.TestCase):
    def test_dl121_archive_payload_is_staged_into_promotable(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = staging_archive(Path(tmp) / "restore.tar.gz")
            staged = br.extract_promotable(archive, tmp)
            root = Path(tmp) / "promotable"
            self.assertEqual(staged["root"], str(root))
            self.assertEqual(staged["promotable"], str(root / "var-lib-mega2"))
            self.assertEqual((root / "var-lib-mega2" / "db" / "pgdata.bin").read_bytes(), b"pgdata-bytes")
            self.assertEqual((root / "var-lib-mega2" / "blobs" / "blob.bin").read_bytes(), b"blob-bytes")
            self.assertEqual(stat.S_IMODE(os.stat(root).st_mode), 0o700)
            self.assertEqual(len(staged["files"]), 2)

    def test_dl121_staging_restores_the_posix_write_bits(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = staging_archive(
                Path(tmp) / "restore.tar.gz",
                files={"db/pgdata.bin": (b"readonly-in-archive", 0o400)},
            )
            staged = br.extract_promotable(archive, tmp)
            target = Path(staged["promotable"]) / "db" / "pgdata.bin"
            self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(target).st_mode) & 0o200, 0o200)
            self.assertTrue(os.access(target, os.W_OK))
            self.assertTrue(os.access(target.parent, os.W_OK))
            self.assertEqual(staged["files"][0]["mode"], 0o600)

    def test_dl121_staging_isolates_the_source_authority_artifact(self):
        with tempfile.TemporaryDirectory() as tmp:
            host_anchor = Path(tmp) / br.AUTHORITY_ARTIFACT
            host_anchor.write_text('{"host": "sentinel"}\n', encoding="utf-8")
            os.chmod(host_anchor, 0o600)
            before = host_anchor.read_bytes()
            archive = staging_archive(
                Path(tmp) / "restore.tar.gz",
                authority={"schema": "mega2.authority.v1", "generation": 99},
            )
            staged = br.extract_promotable(archive, tmp)
            self.assertEqual(host_anchor.read_bytes(), before)
            self.assertTrue(staged["host_authority_untouched"])
            self.assertTrue(staged["source_anchor_isolated"])
            self.assertEqual([item["member"] for item in staged["quarantined"]],
                             ["provenance/" + br.AUTHORITY_ARTIFACT])
            entry = staged["quarantined"][0]
            self.assertEqual(entry["classification"], "provenance-only")
            self.assertFalse(entry["adopted"])
            target = Path(entry["target"])
            self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o400)
            self.assertIn(".quarantine", entry["target"])
            self.assertEqual(json.loads(target.read_text(encoding="utf-8"))["generation"], 99)
            self.assertFalse((Path(staged["promotable"]) / br.AUTHORITY_ARTIFACT).exists())

    def test_dl121_staging_abort_returns_the_pg_preimage_in_reverse_apply_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = FakeDocker(
                containers={"mega2": container_doc("mega2", image_id="sha256:mega2"), "rustfs": container_doc("rustfs", image_id="sha256:rustfs")},
            )
            fence = staging_fence(docker, tmp, "tx-abort")
            pg = FakePg()
            report = br.abort_restore_staging(docker, pg, tmp, fence, "tx-abort")
            self.assertEqual(pg.executed, [
                "REVOKE CONNECT ON DATABASE mega2 FROM PUBLIC",
                "GRANT CONNECT ON DATABASE project TO PUBLIC",
            ])
            self.assertEqual(report["order"], ["mega2", "project"])
            self.assertEqual(report["maintenance_untouched"], None)
            self.assertEqual(report["stage"], "promotable-staging-abort")

    def test_dl121_staging_abort_rebuilds_from_the_rollback_compose(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = FakeDocker(
                containers={"mega2": container_doc("mega2", image_id="sha256:mega2"), "rustfs": container_doc("rustfs", image_id="sha256:rustfs")},
            )
            fence = staging_fence(docker, tmp, "tx-rebuild")
            report = br.abort_restore_staging(docker, FakePg(), tmp, fence, "tx-rebuild")
            self.assertEqual(report["rebuilt"], ["mega2", "rustfs"])
            self.assertEqual(report["compose"], "rollback-compose-tx-rebuild.yml")
            self.assertEqual(report["images"], {
                "mega2": "mega2-rollback-restore/mega2/mega2:tx-rebuild",
                "rustfs": "mega2-rollback-restore/mega2/rustfs:tx-rebuild",
            })
            compose_calls = [call for call in docker.calls if call[0] == "compose"]
            self.assertEqual(len(compose_calls), 2)
            for call in compose_calls:
                self.assertIn("--pull", call)
                self.assertEqual(call[call.index("--pull") + 1], "never")
                self.assertIn("--force-recreate", call)
            self.assertEqual(
                [call[-1] for call in compose_calls], ["mega2", "rustfs"],
            )

    def test_dl121_staging_abort_never_rewrites_the_shared_latest(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = FakeDocker(
                containers={"mega2": container_doc("mega2", image_id="sha256:mega2"), "rustfs": container_doc("rustfs", image_id="sha256:rustfs")},
            )
            fence = staging_fence(docker, tmp, "tx-pin")
            report = br.abort_restore_staging(docker, FakePg(), tmp, fence, "tx-pin")
            self.assertFalse(report["shared_latest_touched"])
            for name, ref in report["images"].items():
                self.assertNotIn(":latest", ref)
            for call in docker.calls:
                self.assertNotIn("latest", " ".join(call))
            self.assertNotIn(":latest", Path(tmp).joinpath("rollback-compose-tx-pin.yml").read_text(encoding="utf-8"))

    def test_dl121_failed_staging_runs_the_reverse_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = staging_archive(Path(tmp) / "restore.tar.gz")
            docker = FakeDocker(
                containers={"mega2": container_doc("mega2", image_id="sha256:mega2"), "rustfs": container_doc("rustfs", image_id="sha256:rustfs")},
            )
            fence = staging_fence(docker, tmp, "tx-fail")
            pg = FakePg()

            def explode(staged):
                raise RuntimeError("staging phase refused")

            with self.assertRaises(RuntimeError):
                br.stage_promotable(
                    docker, pg, tmp, fence, "tx-fail", archive,
                    payload_phase=explode,
                )
            self.assertEqual(pg.executed, [
                "REVOKE CONNECT ON DATABASE mega2 FROM PUBLIC",
                "GRANT CONNECT ON DATABASE project TO PUBLIC",
            ])
            rebuilt = [
                call[-1] for call in docker.calls if call[0] == "compose" and "up" in call
            ]
            self.assertEqual(rebuilt, ["mega2", "rustfs"])
            failed = Path(tmp) / "promotable-failed-tx-fail" / "var-lib-mega2" / "db" / "pgdata.bin"
            self.assertTrue(failed.is_file())
            self.assertFalse((Path(tmp) / "promotable").exists())
            self.assertFalse((failed.parent.parent / br.AUTHORITY_ARTIFACT).exists())

    def test_dl121_restore_cli_entry_stays_closed(self):
        err = io.StringIO()
        out = io.StringIO()
        with mock.patch.object(br, "RESTORE_CLI_OPEN", False):
            code = br.restore_cli(["--non-interactive", "restore", "/nonexistent"], out=out, err=err)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "RESTORE_NOT_YET_ENABLED")
            self.assertEqual(out.getvalue(), "")
        self.assertTrue(br.RESTORE_CLI_OPEN)

    def test_dl121_extraction_fsync_failure_runs_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = staging_archive(Path(tmp) / "restore.tar.gz")
            docker = FakeDocker(
                containers={"mega2": container_doc("mega2", image_id="sha256:mega2"),
                            "rustfs": container_doc("rustfs", image_id="sha256:rustfs")},
            )
            fence = staging_fence(docker, tmp, "tx-fsync")
            pg = FakePg()
            real_fsync = br.os.fsync
            seen = {"count": 0}

            def fail_once(fd):
                seen["count"] += 1
                if seen["count"] == 1:
                    raise OSError(28, "No space left on device")
                return real_fsync(fd)

            with mock.patch.object(br.os, "fsync", side_effect=fail_once):
                with self.assertRaises(OSError):
                    br.stage_promotable(docker, pg, tmp, fence, "tx-fsync", archive)
            self.assertEqual(pg.executed, [
                "REVOKE CONNECT ON DATABASE mega2 FROM PUBLIC",
                "GRANT CONNECT ON DATABASE project TO PUBLIC",
            ])
            self.assertTrue(any(call[0] == "compose" and "up" in call for call in docker.calls))
            self.assertFalse((Path(tmp) / "promotable").exists())

    def test_dl121_abort_uses_persisted_fence_and_refuses_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = FakeDocker(
                containers={"mega2": container_doc("mega2", image_id="sha256:mega2"),
                            "rustfs": container_doc("rustfs", image_id="sha256:rustfs")},
            )
            fence = staging_fence(docker, tmp, "tx-order")
            divergent = json.loads(json.dumps(fence))
            divergent["external_pg_lock_state"]["apply_order"] = ["mega2", "project"]
            pg = FakePg()
            with self.assertRaises(br.BackupError) as caught_divergent:
                br.abort_restore_staging(docker, pg, tmp, divergent, "tx-order")
            self.assertEqual(caught_divergent.exception.code, "RESTORE_FENCE_STATE_SCHEMA")
            self.assertEqual(pg.executed, [])
            with self.assertRaises(br.BackupError) as caught:
                br.abort_restore_staging(docker, FakePg(), tmp, fence, "tx-order", apply_order=[])
            self.assertEqual(caught.exception.code, "RESTORE_APPLY_ORDER_OVERRIDE")
            stored = br.read_restore_fence_state(tmp)
            stored["external_pg_lock_state"]["preimage"].pop("project")
            Path(tmp, br.RESTORE_FENCE_STATE_NAME).write_text(json.dumps(stored), encoding="utf-8")
            with self.assertRaises(br.BackupError) as missing:
                br.abort_restore_staging(docker, FakePg(), tmp, fence, "tx-order")
            self.assertEqual(missing.exception.code, "EXTERNAL_PG_PREIMAGE_MISSING")

    def test_dl121_partial_rollback_compose_refuses_before_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = FakeDocker(
                containers={"mega2": container_doc("mega2", image_id="sha256:mega2"),
                            "rustfs": container_doc("rustfs", image_id="sha256:rustfs")},
            )
            fence = staging_fence(docker, tmp, "tx-partial")
            Path(tmp, "rollback-compose-tx-partial.yml").write_text("services:\n", encoding="utf-8")
            with self.assertRaises(br.BackupError) as caught:
                br.abort_restore_staging(docker, FakePg(), tmp, fence, "tx-partial")
            self.assertEqual(caught.exception.code, "ROLLBACK_COMPOSE_DRIFT")
            self.assertFalse(any(call[0] == "compose" and "up" in call for call in docker.calls))

    def test_dl121_rollback_image_id_must_match_the_fence(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = FakeDocker(
                containers={"mega2": container_doc("mega2", image_id="sha256:mega2"),
                            "rustfs": container_doc("rustfs", image_id="sha256:rustfs")},
            )
            fence = staging_fence(docker, tmp, "tx-id")
            original = docker.run

            def mismatched(argv):
                argv = [str(part) for part in argv]
                if argv[:2] == ["image", "inspect"]:
                    return 0, '[{"Id":"sha256:different"}]', ""
                return original(argv)

            docker.run = mismatched
            with self.assertRaises(br.BackupError) as caught:
                br.rebuild_restore_containers(docker, tmp, fence, "tx-id")
            self.assertEqual(caught.exception.code, "ROLLBACK_IMAGE_MISSING")
            self.assertFalse(any(call[0] == "compose" and "up" in call for call in docker.calls))

    def test_dl121_rebuild_restores_policy_running_state_and_service_definition(self):
        with tempfile.TemporaryDirectory() as tmp:
            mega2 = container_doc("mega2", image_id="sha256:mega2", running=True, policy="unless-stopped")
            rustfs = container_doc("rustfs", image_id="sha256:rustfs", running=False, policy="unless-stopped")
            mega2["Mounts"] = [
                {"Type": "bind", "Source": "/data/mega2", "Destination": "/var/lib/mega2"},
                {"Type": "volume", "Name": "mega2_state", "Source": "/var/lib/docker/volumes/mega2_state/_data",
                 "Destination": "/state"},
            ]
            mega2["HostConfig"]["NetworkMode"] = "mega2_default"
            mega2["Id"] = "0123456789abcdef"
            mega2["NetworkSettings"] = {"Networks": {
                "mega2_default": {"Aliases": ["mega2-core", "mega2", "0123456789ab"]},
            }}
            mega2["Config"].setdefault("Labels", {}).update({"owner": "ops", "com.docker.compose.project": "mega2"})
            mega2["Config"]["Env"] = ["MEGA_DATABASE__DB_URL=postgres://db/mega2"]
            docker = FakeDocker(containers={"mega2": mega2, "rustfs": rustfs})
            fence = br.restore_fence_document(
                "tx-def",
                [mega2, rustfs],
                STAGE_LOCK,
                expected_services=["mega2", "rustfs", "megaui-next"],
            )
            br.tag_restore_containers(docker, fence, "tx-def")
            br.write_restore_rollback_compose(tmp, fence, "tx-def")
            br.open_restore_fence_state(tmp, fence)
            report = br.abort_restore_staging(docker, FakePg(), tmp, fence, "tx-def")
            self.assertEqual(report["runtime"]["mega2"]["restart_policy"], "unless-stopped")
            self.assertTrue(report["runtime"]["mega2"]["running"])
            self.assertFalse(report["runtime"]["rustfs"]["running"])
            self.assertEqual(docker.containers["mega2"]["HostConfig"]["RestartPolicy"]["Name"], "unless-stopped")
            self.assertFalse(docker.containers["rustfs"]["State"]["Running"])
            recovery = Path(tmp, report["recovery_compose"]).read_text(encoding="utf-8")
            self.assertIn("restart: unless-stopped", recovery)
            self.assertIn("/data/mega2:/var/lib/mega2", recovery)
            self.assertIn('    networks:\n      mega2_default:\n        aliases: ["mega2-core", "mega2"]\n', recovery)
            self.assertIn("networks:\n  mega2_default:\n    external: true\n", recovery)
            self.assertIn("mega2_state:/state", recovery)
            self.assertIn("volumes:\n  mega2_state:\n    external: true\n", recovery)
            self.assertIn('      "owner": "ops"', recovery)
            self.assertNotIn("com.docker.compose", recovery)
            self.assertNotIn("network_mode", recovery)
            up_files = [call[call.index("-f") + 1] for call in docker.calls if call[0] == "compose" and "up" in call]
            self.assertTrue(up_files)
            self.assertTrue(all(path.endswith(report["recovery_compose"]) for path in up_files))
            self.assertIn("update", [call[0] for call in docker.calls])

    def test_dl121_recovery_keeps_host_and_container_network_modes(self):
        for mode in ("host", "none", "container:abc"):
            raw = container_doc("mega2")
            raw["HostConfig"]["NetworkMode"] = mode
            raw["NetworkSettings"] = {"Networks": {mode: {}}}
            names = set()
            self.assertEqual(br._recovery_networks(raw, names), ["    network_mode: %s" % br._dl_yaml_scalar(mode)])
            self.assertEqual(names, set())

    def test_dl121_intermediate_directories_are_private_under_any_umask(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = raw_archive(Path(tmp) / "nested.tar.gz", [
                {"name": "redis/appendonlydir/base.rdb", "data": b"A"},
                {"name": "redis/dump.rdb", "data": b"B"},
                {"name": "rustfs/attempt/objects/one", "data": b"C", "mode": 0o755},
                {"name": "rustfs/attempt/rustfs-index.json", "data": b"{}", "mode": 0o640},
            ])
            old = os.umask(0o022)
            try:
                staged = br.extract_promotable(archive, tmp)
            finally:
                os.umask(old)
            root = Path(staged["root"])
            for path in root.rglob("*"):
                if path.is_dir():
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700, path)
            self.assertEqual((root / "payload" / "redis" / "dump.rdb").read_bytes(), b"B")
            self.assertEqual(len(staged["files"]), 4)

    def test_dl121_retry_refuses_mixed_promotable_generations(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = staging_archive(Path(tmp) / "a.tar.gz")
            br.extract_promotable(first, tmp)
            second = staging_archive(Path(tmp) / "b.tar.gz", files={"new.bin": (b"B", 0o600)})
            with self.assertRaises(br.BackupError) as caught:
                br.extract_promotable(second, tmp)
            self.assertEqual(caught.exception.code, "STAGING_RESIDUE")
            self.assertTrue((Path(tmp) / "promotable" / "var-lib-mega2" / "db" / "pgdata.bin").is_file())
            self.assertFalse((Path(tmp) / "promotable" / "var-lib-mega2" / "new.bin").exists())

    def test_dl121_extraction_stays_bound_to_the_admitted_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = staging_archive(root / "a.tar.gz")
            second = staging_archive(root / "b.tar.gz", files={"new.bin": (b"B", 0o600)})
            original = br.archive_preflight

            def swap(path, **kwargs):
                result = original(path, **kwargs)
                second.replace(first)
                return result

            with mock.patch.object(br, "archive_preflight", side_effect=swap):
                with self.assertRaises(br.BackupError) as caught:
                    br.extract_promotable(first, tmp)
            self.assertEqual(caught.exception.code, "ARCHIVE_IDENTITY_CHANGED")
            self.assertFalse((root / "promotable" / "var-lib-mega2" / "new.bin").exists())

    def test_dl121_dot_names_stay_distinct_and_symlinks_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = raw_archive(Path(tmp) / "dots.tar.gz", [
                {"name": ".env", "data": b"A"},
                {"name": "env", "data": b"B"},
            ])
            staged = br.extract_promotable(archive, tmp)
            payload = Path(staged["root"]) / "payload"
            self.assertEqual((payload / ".env").read_bytes(), b"A")
            self.assertEqual((payload / "env").read_bytes(), b"B")
            self.assertEqual(len(staged["files"]), 2)
        with tempfile.TemporaryDirectory() as tmp:
            host = Path(tmp) / br.AUTHORITY_ARTIFACT
            host.write_text('{"host":"sentinel"}\n', encoding="utf-8")
            before = host.read_bytes()
            root = Path(tmp) / "promotable" / "var-lib-mega2"
            root.mkdir(parents=True)
            (root / "x").symlink_to(host)
            archive = staging_archive(Path(tmp) / "link.tar.gz", files={"x": (b"overwrite", 0o600)})
            with self.assertRaises(br.BackupError) as caught:
                br.extract_promotable(archive, tmp)
            self.assertEqual(caught.exception.code, "STAGING_RESIDUE")
            self.assertEqual(host.read_bytes(), before)
            fresh = Path(tmp) / "fresh-link"
            fresh.symlink_to(host)
            with self.assertRaises(br.BackupError) as linked:
                br._write_staging_bytes(fresh, [b"overwrite"], 0o600, stop_at=tmp)
            self.assertEqual(linked.exception.code, "UNSAFE_PATH")
            self.assertEqual(host.read_bytes(), before)

    def test_dl121_pg_recovery_error_does_not_hide_the_staging_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = staging_archive(Path(tmp) / "restore.tar.gz")
            docker = FakeDocker(
                containers={"mega2": container_doc("mega2", image_id="sha256:mega2"),
                            "rustfs": container_doc("rustfs", image_id="sha256:rustfs")},
            )
            fence = staging_fence(docker, tmp, "tx-pg")

            class BrokenPg(FakePg):
                def execute(self, sql, params=()):
                    raise ConnectionError("pg unavailable")

            def explode(staged):
                raise RuntimeError("staging phase refused")

            with self.assertRaises(RuntimeError) as caught:
                br.stage_promotable(docker, BrokenPg(), tmp, fence, "tx-pg", archive, payload_phase=explode)
            self.assertEqual(str(caught.exception), "staging phase refused")
            self.assertIsInstance(caught.exception.__cause__, br.BackupError)
            self.assertTrue(any(call[0] == "compose" and "up" in call for call in docker.calls))

    def test_dl121_guards_cover_preflight_anchor_latest_image_and_absent_services(self):
        self.assertFalse(hasattr(br, "UNSAFE_MEMBER_RULES"))
        with tempfile.TemporaryDirectory() as tmp:
            archive = staging_archive(Path(tmp) / "restore.tar.gz")
            with mock.patch.object(br, "archive_preflight", side_effect=br.BackupError(UNSAFE, "blocked")):
                with self.assertRaises(br.BackupError) as caught:
                    br.extract_promotable(archive, tmp)
                self.assertEqual(caught.exception.code, UNSAFE)
        with tempfile.TemporaryDirectory() as tmp:
            host = Path(tmp) / br.AUTHORITY_ARTIFACT
            host.write_text("before\n", encoding="utf-8")
            archive = staging_archive(Path(tmp) / "restore.tar.gz")
            original = br._write_staging_bytes

            def mutate(target, blocks, mode, **kwargs):
                result = original(target, blocks, mode, **kwargs)
                host.write_text("after\n", encoding="utf-8")
                return result

            with mock.patch.object(br, "_write_staging_bytes", side_effect=mutate):
                with self.assertRaises(br.BackupError) as caught:
                    br.extract_promotable(archive, tmp)
                self.assertEqual(caught.exception.code, "HOST_AUTHORITY_MUTATED")
        with tempfile.TemporaryDirectory() as tmp:
            docker = FakeDocker(
                containers={"mega2": container_doc("mega2", image_id="sha256:mega2"),
                            "rustfs": container_doc("rustfs", image_id="sha256:rustfs")},
            )
            fence = staging_fence(docker, tmp, "tx-guard")
            path = Path(tmp) / "rollback-compose-tx-guard.yml"
            path.write_text(path.read_text(encoding="utf-8").replace(
                "mega2-rollback-restore/mega2/mega2:tx-guard", "mega2:latest"
            ), encoding="utf-8")
            with self.assertRaises(br.BackupError) as latest:
                br.rebuild_restore_containers(docker, tmp, fence, "tx-guard")
            self.assertEqual(latest.exception.code, "SHARED_LATEST_MUTATION")
        with tempfile.TemporaryDirectory() as tmp:
            docker = FakeDocker(
                containers={"mega2": container_doc("mega2", image_id="sha256:mega2"),
                            "rustfs": container_doc("rustfs", image_id="sha256:rustfs")},
                missing_images=(),
            )
            fence = staging_fence(docker, tmp, "tx-miss")
            docker.missing_images.add("mega2-rollback-restore/mega2/mega2:tx-miss")
            with self.assertRaises(br.BackupError) as missing:
                br.rebuild_restore_containers(docker, tmp, fence, "tx-miss")
            self.assertEqual(missing.exception.code, "ROLLBACK_IMAGE_MISSING")
        with tempfile.TemporaryDirectory() as tmp:
            docker = FakeDocker(
                containers={"mega2": container_doc("mega2", image_id="sha256:mega2"),
                            "rustfs": container_doc("rustfs", image_id="sha256:rustfs")},
            )
            fence = staging_fence(docker, tmp, "tx-up")
            original = docker.run

            def fail_up(argv):
                argv = [str(part) for part in argv]
                if argv and argv[0] == "compose" and "up" in argv:
                    return 1, "", "failed"
                return original(argv)

            docker.run = fail_up
            with self.assertRaises(br.BackupError) as failed:
                br.abort_restore_staging(docker, FakePg(), tmp, fence, "tx-up")
            self.assertEqual(failed.exception.code, "ROLLBACK_REBUILD_FAILED")
        with tempfile.TemporaryDirectory() as tmp:
            archive = staging_archive(Path(tmp) / "anchor.tar.gz")
            # A source anchor outside provenance is still quarantined by basename.
            members_archive = raw_archive(Path(tmp) / "base.tar.gz", [
                {"name": "runtime/var-lib-mega2/" + br.AUTHORITY_ARTIFACT, "data": b"{}"},
                {"name": "runtime/var-lib-mega2/data.bin", "data": b"ok"},
            ])
            staged = br.extract_promotable(members_archive, tmp)
            self.assertEqual(len(staged["quarantined"]), 1)
            self.assertFalse((Path(staged["promotable"]) / br.AUTHORITY_ARTIFACT).exists())
            self.assertTrue(archive.exists())
        with tempfile.TemporaryDirectory() as tmp:
            docker = FakeDocker(
                containers={"mega2": container_doc("mega2", image_id="sha256:mega2"),
                            "rustfs": container_doc("rustfs", image_id="sha256:rustfs")},
            )
            fence = staging_fence(docker, tmp, "tx-absent")
            self.assertIn("megaui-next", fence["absent_services"])
            report = br.abort_restore_staging(docker, FakePg(), tmp, fence, "tx-absent")
            self.assertEqual(report["rebuilt"], ["mega2", "rustfs"])
            self.assertNotIn("megaui-next", report["rebuilt"])
            compose_text = Path(tmp, "rollback-compose-tx-absent.yml").read_text(encoding="utf-8")
            self.assertNotIn("megaui-next", compose_text)


class Dl121R3AdditionalTests(unittest.TestCase):
    def test_dl121_staging_rejects_an_archive_replaced_after_admission(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = FakeDocker(containers={"mega2": container_doc("mega2"), "rustfs": container_doc("rustfs")})
            fence = staging_fence(docker, tmp, "tx-admit")
            archive_a = staging_archive(Path(tmp) / "a.tar.gz")
            archive_b = staging_archive(Path(tmp) / "b.tar.gz", files={"runtime/var-lib-mega2/new.bin": (b"different", 0o600)})
            document = json.loads(Path(tmp, "restore-fence-state.json").read_text(encoding="utf-8"))
            admitted = document.setdefault("admitted_archive", {})
            preflight = br.archive_preflight(archive_a)
            admitted["sha256"] = preflight["sha256"]
            Path(tmp, "restore-fence-state.json").write_text(json.dumps(document), encoding="utf-8")
            with self.assertRaises(br.BackupError) as caught:
                br.extract_promotable(archive_b, tmp, admitted=admitted)
            self.assertEqual(caught.exception.code, "ARCHIVE_IDENTITY_CHANGED")

    def test_dl121_recovery_preserves_ports_mounts_env_and_no_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            raw = container_doc("mega2-postgres-1", image_id="sha256:mega2")
            raw["Config"]["Env"] = ["PW=a$bc", "IMG=genedna/mega2:latest"]
            raw["Config"]["User"] = "1000:1000"
            raw["Config"]["Labels"] = {"com.docker.compose.service": "postgres"}
            raw["HostConfig"]["PortBindings"] = {
                "8125/udp": [{"HostIp": "127.0.0.1", "HostPort": "18125"}],
                "5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": "5432"}],
            }
            raw["Mounts"] = [{"Source": "/data/config", "Destination": "/config", "RW": False}]
            fence = br.restore_fence_document("tx-recovery", [raw], STAGE_LOCK)
            fence["rollback_tags"] = {"mega2-postgres-1": "mega2-rollback-restore/mega2/postgres:tx-recovery"}
            text = br.render_restore_recovery_compose(fence, "tx-recovery", {"mega2-postgres-1": raw})
            self.assertIn("127.0.0.1:18125:8125/udp", text)
            self.assertIn("127.0.0.1:5432:5432/tcp", text)
            self.assertIn("/data/config:/config:ro", text)
            self.assertIn("PW=a$$bc", text)
            self.assertIn("postgres:", text)
            self.assertIn("container_name: mega2-postgres-1", text)
            self.assertIn("user:", text)

    def test_dl121_divergent_caller_fence_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = FakeDocker(containers={"mega2": container_doc("mega2"), "rustfs": container_doc("rustfs")})
            fence = staging_fence(docker, tmp, "tx-diverge")
            other = dict(fence)
            other["external_pg_lock_state"] = dict(STAGE_LOCK)
            other["external_pg_lock_state"]["apply_order"] = ["mega2", "project"]
            with self.assertRaises(br.BackupError):
                br.load_persisted_restore_fence(tmp, "tx-diverge", other)

    def test_dl121_residue_is_not_quarantined_by_another_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "promotable"
            root.mkdir()
            sentinel = root / "keep"
            sentinel.write_bytes(b"keep")
            docker = FakeDocker(containers={"mega2": container_doc("mega2")})
            fence = staging_fence(docker, tmp, "tx-residue")
            archive = staging_archive(Path(tmp) / "restore.tar.gz")
            with self.assertRaises(br.BackupError) as caught:
                br.stage_promotable(docker, FakePg(), tmp, fence, "tx-residue", archive)
            self.assertEqual(caught.exception.code, "STAGING_RESIDUE")
            self.assertTrue(sentinel.is_file())
            self.assertFalse((Path(tmp) / "promotable-failed-tx-residue").exists())

