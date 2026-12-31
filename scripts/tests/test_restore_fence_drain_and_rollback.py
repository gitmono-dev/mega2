"""DL-89: restore fence state, fixed rollback compose and the unified drain."""
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import backup_restore as br
from tests.test_backup_fence_and_isolation import FakeDocker as AuthorityDocker


_LAST_ROOT = {"path": ""}


def manifest_doc(**overrides):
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
    """Records every argv; names and full container ids resolve to records."""

    def __init__(self, containers=None, images=None, missing_images=(), inspect_errors=None,
                 timeline=None, stop_ineffective=(), update_ineffective=(), inspect_patch=None):
        self.containers = {name: json.loads(json.dumps(doc)) for name, doc in (containers or {}).items()}
        self.images = set(images or ())
        self.missing_images = set(missing_images)
        self.inspect_errors = dict(inspect_errors or {})
        self.stop_ineffective = set(stop_ineffective)
        self.update_ineffective = set(update_ineffective)
        self.inspect_patch = dict(inspect_patch or {})
        self.tags = {}
        self.calls = []
        self.timeline = timeline

    def _lookup(self, token):
        for key, doc in self.containers.items():
            if key == token or doc.get("Id") == token:
                return key, doc
        return None, None

    def run(self, argv):
        argv = [str(part) for part in argv]
        self.calls.append(argv)
        if self.timeline is not None:
            self.timeline.append(("docker", argv[0], argv[-1]))
        command = argv[0]
        if command == "inspect" and len(argv) == 2:
            key, doc = self._lookup(argv[1])
            if doc is not None:
                payload = json.loads(json.dumps(doc))
                patch = self.inspect_patch.get(argv[1]) or self.inspect_patch.get(key) or {}
                if "running" in patch:
                    payload["State"]["Running"] = patch["running"]
                if "status" in patch:
                    payload["State"]["Status"] = patch["status"]
                if patch.get("drop_running"):
                    payload["State"].pop("Running", None)
                if patch.get("drop_restart"):
                    payload["HostConfig"].pop("RestartPolicy", None)
                return 0, json.dumps([payload]), ""
            return 1, "", "no such container: %s" % argv[1]
        if command == "tag":
            self.tags[argv[2]] = argv[1]
            self.images.add(argv[2])
            return 0, "", ""
        if command == "update":
            key, doc = self._lookup(argv[-1])
            if doc is None:
                return 1, "", "no such container"
            if key in self.update_ineffective or argv[-1] in self.update_ineffective:
                return 0, "", ""
            doc["HostConfig"]["RestartPolicy"]["Name"] = argv[1].split("=", 1)[1]
            return 0, "", ""
        if command == "stop":
            key, doc = self._lookup(argv[-1])
            if doc is None:
                return 1, "", "no such container"
            if key in self.stop_ineffective or argv[-1] in self.stop_ineffective:
                return 0, "", ""
            doc["State"]["Running"] = False
            doc["State"]["Status"] = "exited"
            return 0, "", ""
        if command == "image" and argv[1] == "inspect":
            ref = argv[2]
            if ref in self.inspect_errors:
                return self.inspect_errors[ref]
            if ref in self.missing_images:
                return 1, "", "no such image"
            if ref in self.tags:
                return 0, json.dumps([{"Id": self.tags[ref]}]), ""
            if ref in self.images:
                return 0, json.dumps([{"Id": ref}]), ""
            return 1, "", "no such image"
        return 1, "", "unsupported command: %s" % command


class _ReadonlyClient:
    def __init__(self, database, healthy=True):
        self.database = database
        self.healthy = healthy
        self.closed = False

    def query(self, sql, params=()):
        if not self.healthy:
            raise OSError("database %s refused client work" % self.database)
        if "TRUE AS ok" in sql:
            return [{"ok": True, "matched": True, "readonly": True}]
        return [{"ok": True}]

    def close(self):
        self.closed = True


class _WritableClient:
    def __init__(self, database, healthy=True, fail_write=False):
        self.database = database
        self.healthy = healthy
        self.fail_write = fail_write
        self.writes = []
        self.rolled_back = False
        self.closed = False
        self._value = None

    def execute(self, sql, params=()):
        if not self.healthy or self.fail_write:
            raise OSError("database %s refused a reversible write" % self.database)
        self.writes.append(sql)
        if sql == br.UNRELATED_DB_WRITE_INSERT:
            self._value = 1
        if sql == br.UNRELATED_DB_WRITE_ROLLBACK:
            self._value = None
            self.rolled_back = True
        return 1

    def query(self, sql, params=()):
        if not self.healthy:
            raise OSError("database %s refused client work" % self.database)
        if sql == br.UNRELATED_DB_WRITE_SELECT:
            return [{"n": self._value}]
        return [{"ok": True}]

    def close(self):
        self.closed = True


class FakePg:
    """Answers by SQL substring and records every statement."""

    def __init__(
        self,
        answers=None,
        default=(),
        unreachable=(),
        timeline=None,
        b_healthy=True,
        b_writable=True,
        observer_fail_after=None,
    ):
        self.answers = list(answers or [])
        self.default = list(default)
        self.queries = []
        self.executed = []
        self.unreachable = set(unreachable)
        self.timeline = timeline
        self.b_healthy = b_healthy
        self.b_writable = b_writable
        self.observer_fail_after = observer_fail_after
        self.readonly_calls = []
        self.writable_calls = []
        self.b_clients = []
        self.observers = []

    def _rows(self, sql):
        for needle, rows in self.answers:
            if needle in sql:
                return list(rows(sql) if callable(rows) else rows)
        return list(self.default)

    def query(self, sql, params=()):
        self.queries.append((sql, tuple(params)))
        if self.timeline is not None:
            self.timeline.append(("pg-query", sql))
        rows = self._rows(sql)
        if "pg_terminate_backend(pid)" in sql:
            for row in rows:
                if isinstance(row, dict):
                    row.setdefault("pg_terminate_backend", True)
        return rows

    def execute(self, sql, params=()):
        self.executed.append(sql)
        if self.timeline is not None:
            self.timeline.append(("pg-exec", sql))
        return 1

    def connect_readonly(self, database):
        self.readonly_calls.append(database)
        if database in self.unreachable or not self.b_healthy:
            raise OSError("database %s refused the read-only connection" % database)
        client = _ReadonlyClient(database, healthy=True)
        self.b_clients.append(client)
        return client

    def connect(self, database):
        self.writable_calls.append(database)
        if (
            database in self.unreachable
            or not self.b_writable
            or (self.observer_fail_after is not None and len(self.writable_calls) > self.observer_fail_after)
        ):
            raise OSError("database %s refused the writable observer" % database)
        client = _WritableClient(database, healthy=True)
        self.observers.append(client)
        return client


FENCE_LOCK = {
    "apply_order": ["project", "mega2"],
    "mechanism": "revoke_connect",
    "preimage": {
        "project": {"datacl": ["mega2_app=c/postgres"], "public_connect": False,
                    "role_connect": {"mega2_app": True}},
        "mega2": {"datacl": ["mega2_app=c/mega2"], "public_connect": False,
                  "role_connect": {"mega2_app": True}},
    },
    "revoked": False,
}


def drain_answers(unrelated=True, pending=0, backends=(), prepared=True, installer=()):
    answers = [
        ("FROM pg_prepared_xacts", [{"pending": pending}] if prepared else []),
        ("application_name = %s", list(installer)),
        ("FROM pg_stat_activity", [
            {
                "pid": pid,
                "usename": "postgres",
                "datname": "project",
                "backend_type": "client backend",
                "application_name": "psql",
                "backend_start": "2026-12-17T00:00:00Z",
            }
            for pid in backends
        ]),
        ("FROM pg_database WHERE datname = %s", [{"datname": "other"}] if unrelated else []),
        ("has_database_privilege", [
            {"role": "mega2_app", "db": "project", "ok": False},
            {"role": "mega2_app", "db": "mega2", "ok": False},
        ]),
    ]
    return answers


def old_generation_fence(tx_id, names=("mega2", "rustfs"), absent=("megaui-next",), lock=None):
    containers = [container_doc(name, image_id="sha256:" + name) for name in names]
    return br.restore_fence_document(
        tx_id, containers, lock if lock is not None else FENCE_LOCK,
        expected_services=list(names) + list(absent),
    )


def clean_archive(path):
    data = b"payload-bytes"
    authority = json.dumps(
        {"schema": "mega2.authority.v1", "deployment_id": "dep-0001", "generation": 3},
        sort_keys=True,
    ).encode("utf-8")
    members = [
        {
            "name": "provenance/" + br.AUTHORITY_ARTIFACT,
            "data": authority,
            "mode": 0o400,
            "sha256": hashlib.sha256(authority).hexdigest(),
            "classification": br.PROVENANCE_ONLY,
        },
        {
            "name": "runtime/var-lib-mega2/data.bin",
            "data": data,
            "mode": 0o600,
            "sha256": hashlib.sha256(data).hexdigest(),
            "classification": "payload",
        },
    ]
    document = {
        "schema": br.ARCHIVE_SCHEMA,
        "bundle_kind": br.BUNDLE_KIND_BACKUP,
        "created_at": "2026-12-17T00:00:00Z",
        "members": [
            {key: member[key] for key in ("name", "mode", "sha256", "classification")} | {"size": len(member["data"])}
            for member in members
        ],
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
            info = tarfile.TarInfo(member["name"])
            info.size = len(member["data"])
            info.mode = member["mode"]
            info.mtime = 0
            archive.addfile(info, io.BytesIO(member["data"]))
    os.chmod(path, 0o600)
    return Path(path)


def prepare_drain(tmp, tx_id, names=("mega2",), absent=(), lock=None):
    fence = old_generation_fence(tx_id, names=names, absent=absent, lock=lock)
    br.open_restore_fence_state(tmp, fence)
    docker = FakeDocker(containers={name: container_doc(name, image_id="sha256:" + name) for name in names})
    br.tag_restore_containers(docker, fence, tx_id, authority_root=tmp)
    br.write_restore_rollback_compose(tmp, fence, tx_id)
    return fence, docker


def drain(docker, pg, fence, tmp, tx_id, managed=("project", "mega2"), **kwargs):
    options = {
        "maintenance_db": "postgres",
        "authority_root": tmp,
        "tx_id": tx_id,
    }
    options.update(kwargs)
    return br.drain_old_generation(docker, pg, fence, list(managed), ["mega2_app"], **options)


class RestoreFenceTests(unittest.TestCase):
    def test_dl89_fence_state_holds_the_eleven_field_old_generation_tuple(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_manifest(tmp)
            archive = clean_archive(Path(tmp) / "restore.tar.gz")
            admission = br.restore_admission(
                manifest, docker=AuthorityDocker(Path(manifest).parent), authority_root=tmp, archive_path=archive,
                existing_data=False, confirm_destroy=True,
            )
            document = old_generation_fence("tx-1")
            result = br.open_restore_fence_after_preflight(admission, tmp, document)
            self.assertTrue(result["written"])
            path = br.restore_fence_state_path(tmp)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            stored = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(stored["schema"], br.RESTORE_FENCE_SCHEMA)
            self.assertEqual(stored["op"], "restore")
            self.assertEqual(stored["tx_id"], "tx-1")
            for snapshot in stored["services"].values():
                self.assertEqual(sorted(snapshot), sorted(br.SERVICE_SNAPSHOT_FIELDS))
                self.assertEqual(len(snapshot), 11)
            self.assertEqual(stored["absent_services"], ["megaui-next"])
            self.assertEqual(stored["external_pg_lock_state"], FENCE_LOCK)
            self.assertEqual(br.read_restore_fence_state(tmp)["tx_id"], "tx-1")
            self.assertEqual(admission["authority_root"], str(Path(tmp)))
            self.assertEqual(admission["op"], "restore")

    def test_dl89_fence_state_refuses_to_write_without_a_passing_admission(self):
        with tempfile.TemporaryDirectory() as tmp:
            document = old_generation_fence("tx-1")
            complete = {
                "ok": True,
                "committed": False,
                "writes": [],
                "op": "restore",
                "authority_root": tmp,
                "authority": {"allowed": True},
                "archive": {"sha256": "a" * 64},
                "confirm": {"existing": False, "confirm_destroy": True},
            }
            cases = (
                {"ok": False, "committed": True},
                dict(complete, ok=False),
                dict(complete, committed=True),
                dict(complete, writes=["x"]),
                dict(complete, authority={"allowed": False}),
                dict(complete, archive={"sha256": "x"}),
                dict(complete, confirm=None),
                {key: complete[key] for key in ("ok", "committed", "writes", "authority", "archive")},
            )
            for admission in cases:
                with self.subTest(admission=admission):
                    with self.assertRaises(br.BackupError) as caught:
                        br.open_restore_fence_after_preflight(admission, tmp, document)
                    self.assertEqual(caught.exception.code, "RESTORE_ADMISSION_INCOMPLETE")
                    self.assertFalse(br.restore_fence_state_path(tmp).exists())

    def test_dl89_admission_is_bound_to_the_destination_root(self):
        with tempfile.TemporaryDirectory() as source, tempfile.TemporaryDirectory() as dest:
            manifest = write_manifest(source)
            archive = clean_archive(Path(source) / "restore.tar.gz")
            admission = br.restore_admission(
                manifest, docker=AuthorityDocker(Path(manifest).parent), authority_root=source, archive_path=archive,
                existing_data=False, confirm_destroy=True,
            )
            document = old_generation_fence("tx-bind")
            with self.assertRaises(br.BackupError) as caught:
                br.open_restore_fence_after_preflight(admission, dest, document)
            self.assertEqual(caught.exception.code, "RESTORE_ADMISSION_INCOMPLETE")
            self.assertEqual(list(Path(dest).iterdir()), [])
            self.assertFalse(br.restore_fence_state_path(dest).exists())

    def test_dl89_reentry_keeps_the_first_fence_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = old_generation_fence("tx-first")
            initial = br.open_restore_fence_state(tmp, first)
            path = br.restore_fence_state_path(tmp)
            before = path.read_bytes()
            second = br.restore_fence_document(
                "tx-second", [container_doc("megaui-next", image_id="sha256:ccc")], {"apply_order": ["other"]}
            )
            again = br.open_restore_fence_state(tmp, dict(first, created_at="later"))
            self.assertTrue(initial["written"])
            self.assertFalse(again["written"])
            self.assertTrue(again["reused"])
            self.assertNotIn("unchanged", again)
            self.assertEqual(path.read_bytes(), before)
            # Another transaction never receives the stored fence as its own.
            with self.assertRaises(br.BackupError) as foreign:
                br.open_restore_fence_state(tmp, second)
            self.assertEqual(foreign.exception.code, "RESTORE_FENCE_TX_MISMATCH")
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["tx_id"], "tx-first")
            path.write_bytes(b'{"schema":"bogus"}\n')
            os.chmod(path, 0o600)
            with self.assertRaises(br.BackupError) as caught:
                br.open_restore_fence_state(tmp, second)
            self.assertEqual(caught.exception.code, "RESTORE_FENCE_STATE_SCHEMA")

    def test_dl89_concurrent_fence_publication_keeps_the_first_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = old_generation_fence("tx-a")
            second = old_generation_fence("tx-b", names=("megaui-next",), absent=())
            started = threading.Barrier(2)
            results = {}

            def publish(label, document):
                started.wait()
                try:
                    results[label] = br.open_restore_fence_state(tmp, document)
                except br.BackupError as exc:
                    results[label] = exc

            threads = [
                threading.Thread(target=publish, args=("a", first)),
                threading.Thread(target=publish, args=("b", second)),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            path = br.restore_fence_state_path(tmp)
            stored = json.loads(path.read_text(encoding="utf-8"))
            winners = [label for label, result in results.items() if isinstance(result, dict) and result["written"]]
            losers = [result for result in results.values() if isinstance(result, br.BackupError)]
            self.assertEqual(len(winners), 1)
            self.assertEqual(stored["tx_id"], "tx-a" if winners == ["a"] else "tx-b")
            self.assertEqual(len(losers), 1)
            self.assertIn(losers[0].code, ("RESTORE_FENCE_TX_MISMATCH", "FENCE_STATE_SYNC_PENDING"))
            self.assertEqual(path.read_bytes(), (json.dumps(stored, indent=2, sort_keys=True) + "\n").encode("utf-8"))

    def test_dl89_rollback_tag_marks_every_existing_container(self):
        fence = old_generation_fence("tx-tag")
        docker = FakeDocker(containers={"mega2": container_doc("mega2"), "rustfs": container_doc("rustfs")})
        tags = br.tag_restore_containers(docker, fence, "tx-tag")
        self.assertEqual(sorted(tags), ["mega2", "rustfs"])
        self.assertEqual(tags["mega2"], "mega2-rollback-restore/mega2/mega2:tx-tag")
        self.assertEqual(tags["rustfs"], "mega2-rollback-restore/mega2/rustfs:tx-tag")
        self.assertNotIn("megaui-next", tags)
        tag_calls = [call for call in docker.calls if call[0] == "tag"]
        self.assertEqual(len(tag_calls), 2)
        self.assertEqual(tag_calls[0], ["tag", "sha256:mega2", "mega2-rollback-restore/mega2/mega2:tx-tag"])
        self.assertEqual(fence["rollback_tags"], tags)
        fence["services"]["mega2"]["image_id"] = "sha256:bbb"
        with self.assertRaises(br.BackupError) as caught:
            br.tag_restore_containers(docker, fence, "tx-tag")
        self.assertEqual(caught.exception.code, "ROLLBACK_TAG_FAILED")
        self.assertEqual(docker.tags["mega2-rollback-restore/mega2/mega2:tx-tag"], "sha256:mega2")

    def test_dl89_uncertain_tag_inspect_does_not_overwrite_the_first_image(self):
        fence = old_generation_fence("tx-unc")
        docker = FakeDocker(containers={"mega2": container_doc("mega2"), "rustfs": container_doc("rustfs")})
        tags = br.tag_restore_containers(docker, fence, "tx-unc")
        first = dict(docker.tags)
        docker.inspect_errors[tags["mega2"]] = (1, "", "daemon timeout")
        with self.assertRaises(br.BackupError) as caught:
            br.tag_restore_containers(docker, fence, "tx-unc")
        self.assertEqual(caught.exception.code, "ROLLBACK_TAG_INSPECT_UNCERTAIN")
        self.assertEqual(docker.tags, first)
        docker.inspect_errors[tags["mega2"]] = (0, "{", "")
        with self.assertRaises(br.BackupError) as malformed:
            br.tag_restore_containers(docker, fence, "tx-unc")
        self.assertEqual(malformed.exception.code, "ROLLBACK_TAG_INSPECT_UNCERTAIN")
        self.assertEqual(docker.tags["mega2-rollback-restore/mega2/mega2:tx-unc"], "sha256:mega2")

    def test_dl89_rollback_tagging_never_rewrites_the_shared_latest(self):
        fence = old_generation_fence("tx-pin")
        docker = FakeDocker(containers={"mega2": container_doc("mega2"), "rustfs": container_doc("rustfs")})
        tags = br.tag_restore_containers(docker, fence, "tx-pin")
        for tag in tags.values():
            self.assertNotIn(":latest", tag)
        for call in docker.calls:
            self.assertNotIn("latest", " ".join(call))
        with self.assertRaises(br.BackupError) as caught:
            br.restore_rollback_tag("mega2", "mega2", "latest")
        self.assertEqual(caught.exception.code, "SHARED_LATEST_MUTATION")
        for bad in ("tx/../x", "Tx:1", "x" * 200, "tx..id"):
            with self.subTest(tx_id=bad):
                with self.assertRaises(br.BackupError) as invalid:
                    br.restore_rollback_tag("mega2", "mega2", bad)
                self.assertEqual(invalid.exception.code, "RESTORE_TX_ID_INVALID")

    def test_dl89_tagging_refuses_a_mismatched_fence_tx_id(self):
        fence = old_generation_fence("tx-tag")
        docker = FakeDocker(containers={"mega2": container_doc("mega2"), "rustfs": container_doc("rustfs")})
        with self.assertRaises(br.BackupError) as caught:
            br.tag_restore_containers(docker, fence, "tx-other")
        self.assertEqual(caught.exception.code, "ROLLBACK_TAG_FAILED")
        self.assertEqual(docker.tags, {})

    def test_dl89_fixed_rollback_compose_references_the_rollback_tags(self):
        with tempfile.TemporaryDirectory() as tmp:
            fence = old_generation_fence("tx-comp")
            docker = FakeDocker(containers={"mega2": container_doc("mega2"), "rustfs": container_doc("rustfs")})
            with self.assertRaises(br.BackupError) as missing:
                br.render_restore_rollback_compose(fence, "tx-comp")
            self.assertEqual(missing.exception.code, "ROLLBACK_TAG_FAILED")
            br.tag_restore_containers(docker, fence, "tx-comp")
            path = br.write_restore_rollback_compose(tmp, fence, "tx-comp")
            self.assertEqual(path.name, "rollback-compose-tx-comp.yml")
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            text = path.read_text(encoding="utf-8")
            self.assertIn("image: mega2-rollback-restore/mega2/mega2:tx-comp", text)
            self.assertIn("image: mega2-rollback-restore/mega2/rustfs:tx-comp", text)
            self.assertNotIn(":latest", text)
            self.assertNotIn("megaui-next", text)
            self.assertEqual(fence["rollback_compose"], "rollback-compose-tx-comp.yml")
            pinned = br.parse_rollback_compose(text)
            self.assertEqual(pinned, {
                "mega2": "mega2-rollback-restore/mega2/mega2:tx-comp",
                "rustfs": "mega2-rollback-restore/mega2/rustfs:tx-comp",
            })
            leftovers = [p.name for p in Path(tmp).iterdir() if p.name.endswith(".tmp")]
            self.assertEqual(leftovers, [])

    def test_dl89_concurrent_compose_writers_keep_complete_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "rollback-compose-tx-race.yml"
            started = threading.Barrier(2)
            payloads = {
                "a": "services:\n  mega2:\n    image: tag-a\n",
                "b": "services:\n  mega2:\n    image: tag-b\n",
            }

            def publish(label):
                started.wait()
                br.write_private_file(path, payloads[label])

            threads = [threading.Thread(target=publish, args=(label,)) for label in ("a", "b")]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            text = path.read_text(encoding="utf-8")
            self.assertIn(text, payloads.values())
            self.assertNotEqual(text, "")
            leftovers = [p.name for p in Path(tmp).iterdir() if p.name.endswith(".tmp")]
            self.assertEqual(leftovers, [])

    def test_dl89_drain_revokes_connect_on_every_managed_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            timeline = []
            fence, docker = prepare_drain(tmp, "tx-drain", names=("mega2", "rustfs"), absent=("megaui-next",))
            docker.timeline = timeline
            pg = FakePg(answers=drain_answers(), timeline=timeline)
            report = drain(
                docker, pg, fence, tmp, "tx-drain",
                managed=("project", "mega2"), unrelated_db="other",
            )
            self.assertEqual(pg.executed, [
                "REVOKE CONNECT ON DATABASE project FROM PUBLIC, mega2_app",
                "REVOKE CONNECT ON DATABASE mega2 FROM PUBLIC, mega2_app",
            ])
            self.assertEqual(report["lock"]["mechanism"], "revoke_connect")
            self.assertEqual(report["lock"]["preimage"]["project"]["public_connect"], False)
            self.assertEqual(report["drain_order"], list(br.RESTORE_DRAIN_ORDER))
            self.assertEqual(report["executed"], ["revoke", "stop", "terminate", "prepared", "writers"])
            self.assertEqual(report["prepared_xacts"], 0)
            self.assertEqual(report["backends"], [])
            self.assertTrue(any(call[0] == "stop" for call in docker.calls))
            self.assertTrue(any("pg_terminate_backend" in sql for sql, _params in pg.queries))
            kinds = []
            for event in timeline:
                if event[0] == "pg-exec" and event[1].startswith("REVOKE CONNECT"):
                    kinds.append("revoke")
                elif event[0] == "pg-query" and "pg_prepared_xacts" in event[1]:
                    kinds.append("prepared")
                elif event[0] == "pg-query" and "FROM pg_stat_activity" in event[1] and "pid = ANY" not in event[1] and "pg_terminate_backend" not in event[1]:
                    kinds.append("writers")
            self.assertLess(kinds.index("revoke"), kinds.index("prepared"))
            self.assertLess(kinds.index("prepared"), kinds.index("writers"))

    def test_dl89_documented_drain_order_is_kept_with_successor_doubles(self):
        with tempfile.TemporaryDirectory() as tmp:
            timeline = []
            fence, docker = prepare_drain(tmp, "tx-order", names=("mega2",))
            pg = FakePg(answers=drain_answers(), timeline=timeline)
            report = drain(docker, pg, fence, tmp, "tx-order", unrelated_db="other")
            self.assertEqual(tuple(report["drain_order"]), br.RESTORE_DRAIN_ORDER)
            self.assertEqual(report["executed"], ["revoke", "stop", "terminate", "prepared", "writers"])
            revoke_at = next(i for i, event in enumerate(timeline) if event[0] == "pg-exec" and event[1].startswith("REVOKE"))
            prepared_at = next(i for i, event in enumerate(timeline) if event[0] == "pg-query" and "pg_prepared_xacts" in event[1])
            self.assertLess(revoke_at, prepared_at)
            self.assertEqual(report["backends"], [])

    def test_dl89_drain_refuses_when_prepared_xacts_remain(self):
        with tempfile.TemporaryDirectory() as tmp:
            fence, docker = prepare_drain(tmp, "tx-2pc")
            pg = FakePg(answers=drain_answers(pending=1))
            with self.assertRaises(br.BackupError) as caught:
                drain(docker, pg, fence, tmp, "tx-2pc", unrelated_db="other")
            self.assertEqual(caught.exception.code, "EXTERNAL_PG_PREPARED_XACTS_PRESENT")
        with tempfile.TemporaryDirectory() as tmp:
            missing = FakePg(answers=drain_answers(prepared=False))
            fence, docker = prepare_drain(tmp, "tx-2pc-missing")
            with self.assertRaises(br.BackupError) as missing_caught:
                drain(docker, missing, fence, tmp, "tx-2pc-missing", unrelated_db="other")
            self.assertEqual(missing_caught.exception.code, "EXTERNAL_PG_PREPARED_XACTS_PRESENT")
        with tempfile.TemporaryDirectory() as tmp:
            null_pg = FakePg(answers=drain_answers())
            null_pg.answers[0] = ("FROM pg_prepared_xacts", [{"pending": None}])
            fence, docker = prepare_drain(tmp, "tx-2pc-null")
            with self.assertRaises(br.BackupError) as null_caught:
                drain(docker, null_pg, fence, tmp, "tx-2pc-null", unrelated_db="other")
            self.assertEqual(null_caught.exception.code, "EXTERNAL_PG_PREPARED_XACTS_PRESENT")
        with tempfile.TemporaryDirectory() as tmp:
            many = FakePg(answers=drain_answers())
            many.answers[0] = ("FROM pg_prepared_xacts", [{"pending": 0}, {"pending": 0}])
            fence, docker = prepare_drain(tmp, "tx-2pc-many")
            with self.assertRaises(br.BackupError) as many_caught:
                drain(docker, many, fence, tmp, "tx-2pc-many", unrelated_db="other")
            self.assertEqual(many_caught.exception.code, "EXTERNAL_PG_PREPARED_XACTS_PRESENT")

    def test_dl89_prepared_xacts_are_rechecked_after_writers_disappear(self):
        with tempfile.TemporaryDirectory() as tmp:
            fence, docker = prepare_drain(tmp, "tx-stale")
            state = {"prepared": 0, "activity": 0}

            def prepared(_sql):
                state["prepared"] += 1
                if state["prepared"] == 1:
                    return [{"pending": 0}]
                return [{"pending": 1}]

            def activity(_sql):
                state["activity"] += 1
                if state["activity"] == 1:
                    return [{
                        "pid": 201,
                        "usename": "postgres",
                        "datname": "project",
                        "backend_type": "client backend",
                    }]
                return []

            pg = FakePg(answers=[
                ("FROM pg_prepared_xacts", prepared),
                ("application_name = %s", []),
                ("FROM pg_stat_activity", activity),
                ("FROM pg_database WHERE datname = %s", [{"datname": "other"}]),
                ("has_database_privilege", [
                    {"role": "mega2_app", "db": "project", "ok": False},
                    {"role": "mega2_app", "db": "mega2", "ok": False},
                ]),
            ])
            with mock.patch.object(br.time, "sleep", return_value=None):
                with self.assertRaises(br.BackupError) as caught:
                    drain(docker, pg, fence, tmp, "tx-stale", unrelated_db="other")
            self.assertEqual(caught.exception.code, "EXTERNAL_PG_PREPARED_XACTS_PRESENT")
            self.assertGreaterEqual(state["prepared"], 2)

    def test_dl89_drain_keeps_the_unrelated_database_b_healthy(self):
        with tempfile.TemporaryDirectory() as tmp:
            fence, docker = prepare_drain(tmp, "tx-b")
            pg = FakePg(answers=drain_answers())
            report = drain(
                docker, pg, fence, tmp, "tx-b",
                managed=("project", "mega2"), unrelated_db="other",
            )
            self.assertTrue(report["unrelated_db_healthy"])
            self.assertEqual(report["unrelated_db"], "other")
            self.assertTrue(report["unrelated_db_catalog"])
            stages = [item["stage"] for item in report["unrelated_db_observer"]]
            self.assertEqual(stages, ["before", "revoke", "stop", "terminate", "prepared", "writers", "after"])
            self.assertTrue(all(item["writable"] is True and item["rolled_back"] is True for item in report["unrelated_db_observer"]))
            self.assertEqual(len(pg.writable_calls), 7)
            self.assertGreaterEqual(len(pg.readonly_calls), 5)
            self.assertTrue(all(client.rolled_back for client in pg.observers))
            self.assertTrue(all(br.UNRELATED_DB_WRITE_INSERT in client.writes for client in pg.observers))
            touched = list(report["statements"])
            self.assertFalse(br.statements_touch_database(touched, "other"))
            for statement in pg.executed:
                self.assertFalse(br.statements_touch_database([statement], "other"), statement)

        with tempfile.TemporaryDirectory() as tmp:
            overlap_fence, overlap_docker = prepare_drain(tmp, "tx-overlap")
            overlap = FakePg(answers=drain_answers())
            with self.assertRaises(br.BackupError) as overlapped:
                drain(
                    overlap_docker, overlap, overlap_fence, tmp, "tx-overlap",
                    managed=("project", "other"), unrelated_db="other",
                )
            self.assertEqual(overlapped.exception.code, "EXTERNAL_PG_UNRELATED_DB_TOUCHED")
            self.assertEqual(overlap.executed, [])

        with tempfile.TemporaryDirectory() as tmp:
            case_fence, case_docker = prepare_drain(tmp, "tx-case")
            case_pg = FakePg(answers=drain_answers())
            with self.assertRaises(br.BackupError) as case_caught:
                drain(
                    case_docker, case_pg, case_fence, tmp, "tx-case",
                    managed=("Project",), unrelated_db="project",
                )
            self.assertEqual(case_caught.exception.code, "UNSAFE_IDENTIFIER")
            self.assertEqual(case_pg.executed, [])

        with tempfile.TemporaryDirectory() as tmp:
            broken_fence, broken_docker = prepare_drain(tmp, "tx-broken")
            broken = FakePg(answers=drain_answers(unrelated=True), b_healthy=False)
            with self.assertRaises(br.BackupError) as broken_caught:
                drain(
                    broken_docker, broken, broken_fence, tmp, "tx-broken",
                    managed=("project", "mega2"), unrelated_db="other",
                )
            self.assertEqual(broken_caught.exception.code, "EXTERNAL_PG_UNRELATED_DB_ISOLATION")
            self.assertEqual(broken.executed, [])

        with tempfile.TemporaryDirectory() as tmp:
            write_fence, write_docker = prepare_drain(tmp, "tx-write")
            blocked = FakePg(answers=drain_answers(), b_writable=False)
            with self.assertRaises(br.BackupError) as write_caught:
                drain(
                    write_docker, blocked, write_fence, tmp, "tx-write",
                    managed=("project", "mega2"), unrelated_db="other",
                )
            self.assertEqual(write_caught.exception.code, "EXTERNAL_PG_UNRELATED_DB_ISOLATION")
            self.assertEqual(blocked.executed, [])

        with tempfile.TemporaryDirectory() as tmp:
            mid_fence, mid_docker = prepare_drain(tmp, "tx-mid")
            mid = FakePg(answers=drain_answers(), observer_fail_after=1)
            with self.assertRaises(br.BackupError) as mid_caught:
                drain(
                    mid_docker, mid, mid_fence, tmp, "tx-mid",
                    managed=("project", "mega2"), unrelated_db="other",
                )
            self.assertEqual(mid_caught.exception.code, "EXTERNAL_PG_UNRELATED_DB_ISOLATION")
            self.assertTrue(mid.executed)

    def test_dl89_drain_refuses_without_rollback_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            fence = old_generation_fence("tx-bare", names=("mega2",), absent=())
            br.open_restore_fence_state(tmp, fence)
            docker = FakeDocker(containers={"mega2": container_doc("mega2")})
            pg = FakePg(answers=drain_answers())
            with self.assertRaises(br.BackupError) as caught:
                drain(docker, pg, fence, tmp, "tx-bare")
            self.assertEqual(caught.exception.code, "ROLLBACK_TAG_FAILED")
            self.assertEqual(pg.executed, [])

        with tempfile.TemporaryDirectory() as tmp:
            fence, docker = prepare_drain(tmp, "tx-nofile")
            br.rollback_compose_path(tmp, "tx-nofile").unlink()
            pg = FakePg(answers=drain_answers())
            with self.assertRaises(br.BackupError) as missing:
                drain(docker, pg, fence, tmp, "tx-nofile")
            self.assertEqual(missing.exception.code, "ROLLBACK_COMPOSE_MISSING")
            self.assertEqual(pg.executed, [])

        with tempfile.TemporaryDirectory() as tmp:
            fence, docker = prepare_drain(tmp, "tx-mismatch")
            path = br.rollback_compose_path(tmp, "tx-mismatch")
            path.write_text(path.read_text(encoding="utf-8").replace("tx-mismatch", "tx-other"), encoding="utf-8")
            os.chmod(path, 0o600)
            pg = FakePg(answers=drain_answers())
            with self.assertRaises(br.BackupError) as mismatched:
                drain(docker, pg, fence, tmp, "tx-mismatch")
            self.assertEqual(mismatched.exception.code, "ROLLBACK_COMPOSE_MISSING")
            self.assertEqual(pg.executed, [])

        with tempfile.TemporaryDirectory() as tmp:
            fence, docker = prepare_drain(tmp, "tx-extra")
            path = br.rollback_compose_path(tmp, "tx-extra")
            path.write_text(path.read_text(encoding="utf-8") + "  extra:\n    image: other\n", encoding="utf-8")
            os.chmod(path, 0o600)
            pg = FakePg(answers=drain_answers())
            with self.assertRaises(br.BackupError) as extra:
                drain(docker, pg, fence, tmp, "tx-extra")
            self.assertEqual(extra.exception.code, "ROLLBACK_COMPOSE_MISSING")
            self.assertEqual(pg.executed, [])

    def test_dl89_missing_pin_and_divergent_inventory_refuse_before_revoke(self):
        with tempfile.TemporaryDirectory() as tmp:
            fence, docker = prepare_drain(tmp, "tx-pinmiss")
            docker.tags.clear()
            pg = FakePg(answers=drain_answers())
            with self.assertRaises(br.BackupError) as caught:
                drain(docker, pg, fence, tmp, "tx-pinmiss")
            self.assertEqual(caught.exception.code, "ROLLBACK_TAG_FAILED")
            self.assertEqual(pg.executed, [])

        with tempfile.TemporaryDirectory() as tmp:
            fence, docker = prepare_drain(tmp, "tx-div", names=("mega2", "rustfs"), absent=("megaui-next",))
            fence["absent_services"] = ["mega2", "rustfs"]
            pg = FakePg(answers=drain_answers())
            with self.assertRaises(br.BackupError) as diverged:
                drain(docker, pg, fence, tmp, "tx-div", managed=("project", "mega2"))
            self.assertEqual(diverged.exception.code, "RESTORE_FENCE_STATE_SCHEMA")
            self.assertEqual(pg.executed, [])

        with tempfile.TemporaryDirectory() as tmp:
            fence, docker = prepare_drain(tmp, "tx-id")
            docker.containers["mega2"]["Id"] = "cid-replaced"
            pg = FakePg(answers=drain_answers())
            with self.assertRaises(br.BackupError) as replaced:
                drain(docker, pg, fence, tmp, "tx-id")
            self.assertEqual(replaced.exception.code, "RESTORE_CONTAINER_MISMATCH")
            self.assertEqual(pg.executed, [])

        with tempfile.TemporaryDirectory() as tmp:
            fence, docker = prepare_drain(tmp, "tx-bind")
            pg = FakePg(answers=drain_answers())
            with self.assertRaises(br.BackupError) as tx_caught:
                drain(docker, pg, fence, tmp, "tx-other")
            self.assertEqual(tx_caught.exception.code, "RESTORE_FENCE_STATE_SCHEMA")
            self.assertEqual(pg.executed, [])

    def test_dl89_drain_refuses_remaining_writers_and_reuses_preimage(self):
        with tempfile.TemporaryDirectory() as tmp:
            fence, docker = prepare_drain(tmp, "tx-writers")
            pg = FakePg(answers=drain_answers(backends=(201,)))
            with mock.patch.object(br.time, "sleep", return_value=None):
                with self.assertRaises(br.BackupError) as caught:
                    drain(docker, pg, fence, tmp, "tx-writers", unrelated_db="other")
            self.assertEqual(caught.exception.code, "RESTORE_WRITERS_PRESENT")
            self.assertNotIn("usename", br.OLD_GEN_BACKENDS_SQL.split("WHERE", 1)[1])
            self.assertNotIn("backend_type = 'client backend'", br.OLD_GEN_BACKENDS_SQL)

        with tempfile.TemporaryDirectory() as tmp:
            fence, docker = prepare_drain(tmp, "tx-vacuum")
            vacuum = FakePg(answers=drain_answers())
            vacuum.answers[2] = ("FROM pg_stat_activity", [{
                "pid": 9,
                "usename": None,
                "datname": "project",
                "backend_type": "autovacuum worker",
            }])
            with self.assertRaises(br.BackupError) as vacuum_caught:
                drain(docker, vacuum, fence, tmp, "tx-vacuum", unrelated_db="other")
            self.assertEqual(vacuum_caught.exception.code, "RESTORE_WRITERS_PRESENT")

        with tempfile.TemporaryDirectory() as tmp:
            fence, docker = prepare_drain(tmp, "tx-installer")
            identity = {
                "pid": 201,
                "application_name": br.INSTALLER_APPLICATION_NAME,
                "backend_start": "2026-12-17T00:00:01Z",
            }
            proven = FakePg(answers=drain_answers(
                backends=(201,),
                installer=[{
                    "pid": 201,
                    "application_name": br.INSTALLER_APPLICATION_NAME,
                    "backend_start": "2026-12-17T00:00:01Z",
                }],
            ))
            proven.answers[2] = ("FROM pg_stat_activity", [{
                "pid": 201,
                "usename": "postgres",
                "datname": "project",
                "backend_type": "client backend",
                "application_name": br.INSTALLER_APPLICATION_NAME,
                "backend_start": "2026-12-17T00:00:01Z",
            }])
            report = drain(
                docker, proven, fence, tmp, "tx-installer",
                installer_identity=(identity,),
                unrelated_db="other",
            )
            self.assertEqual(report["backends"], [])

        with tempfile.TemporaryDirectory() as tmp:
            fence, docker = prepare_drain(tmp, "tx-reuse")
            reused = FakePg(answers=drain_answers(backends=(201,)))
            with mock.patch.object(br.time, "sleep", return_value=None):
                with self.assertRaises(br.BackupError) as reused_caught:
                    drain(
                        docker, reused, fence, tmp, "tx-reuse",
                        installer_identity=({
                            "pid": 201,
                            "application_name": br.INSTALLER_APPLICATION_NAME,
                            "backend_start": "2026-12-17T00:00:01Z",
                        },),
                        unrelated_db="other",
                    )
            self.assertEqual(reused_caught.exception.code, "RESTORE_WRITERS_PRESENT")

        with tempfile.TemporaryDirectory() as tmp:
            fence, docker = prepare_drain(tmp, "tx-retry")
            state = {"n": 0}

            def flaky(_sql):
                if "pg_terminate_backend" in _sql:
                    return []
                state["n"] += 1
                if state["n"] == 1:
                    return [{
                        "pid": 201,
                        "usename": "postgres",
                        "datname": "project",
                        "backend_type": "client backend",
                    }]
                return []

            retry = FakePg(answers=drain_answers())
            retry.answers[2] = ("FROM pg_stat_activity", flaky)
            with mock.patch.object(br.time, "sleep", return_value=None) as slept:
                report = drain(docker, retry, fence, tmp, "tx-retry", unrelated_db="other")
            self.assertEqual(report["backends"], [])
            self.assertGreaterEqual(slept.call_count, 1)

        with tempfile.TemporaryDirectory() as tmp:
            fence, docker = prepare_drain(tmp, "tx-reentry")
            first = FakePg(answers=drain_answers())
            report = drain(docker, first, fence, tmp, "tx-reentry", unrelated_db="other")
            self.assertFalse(report["lock"]["preimage"]["project"]["public_connect"])
            second = FakePg(answers=drain_answers())
            again = drain(docker, second, fence, tmp, "tx-reentry", unrelated_db="other")
            self.assertFalse(again["lock"]["preimage"]["project"]["public_connect"])
            self.assertFalse(any("datacl" in sql for sql, _params in second.queries))

    def test_dl89_preimage_coverage_and_scope_refuse_before_revoke(self):
        with tempfile.TemporaryDirectory() as tmp:
            fence, docker = prepare_drain(tmp, "tx-extra-db")
            pg = FakePg(answers=drain_answers())
            with self.assertRaises(br.BackupError) as extra:
                drain(docker, pg, fence, tmp, "tx-extra-db", managed=("project", "extra"))
            self.assertEqual(extra.exception.code, "EXTERNAL_PG_LOCK_STATE_MISSING")
            self.assertEqual(pg.executed, [])

        with tempfile.TemporaryDirectory() as tmp:
            empty_lock = {"apply_order": [], "preimage": {}, "revoked": False}
            fence, docker = prepare_drain(tmp, "tx-empty", lock=empty_lock)
            pg = FakePg(answers=drain_answers())
            with self.assertRaises(br.BackupError) as empty:
                drain(docker, pg, fence, tmp, "tx-empty")
            self.assertEqual(empty.exception.code, "EXTERNAL_PG_LOCK_STATE_MISSING")
            self.assertEqual(pg.executed, [])

        with tempfile.TemporaryDirectory() as tmp:
            fence, docker = prepare_drain(tmp, "tx-scope")
            pg = FakePg(answers=drain_answers())
            with self.assertRaises(br.BackupError) as scope:
                drain(docker, pg, fence, tmp, "tx-scope", managed=("postgres", "mega2"))
            self.assertEqual(scope.exception.code, "EXTERNAL_PG_MAINTENANCE_SCOPE")
            self.assertEqual(pg.executed, [])

        with tempfile.TemporaryDirectory() as tmp:
            fence, docker = prepare_drain(tmp, "tx-none")
            pg = FakePg(answers=drain_answers())
            with self.assertRaises(br.BackupError) as none:
                drain(docker, pg, fence, tmp, "tx-none", managed=())
            self.assertEqual(none.exception.code, "EXTERNAL_PG_LOCK_STATE_MISSING")
            self.assertEqual(pg.executed, [])

def _cli_env(tmp):
    env = {key: os.environ[key] for key in ("PATH",) if key in os.environ}
    env.update({
        "HOME": str(tmp),
        "TMPDIR": str(tmp),
        "MEGA2_DEPLOY_DIR": str(tmp),
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    return env


class ScopePg(FakePg):
    """Terminate only sessions that the statement's own predicates select."""

    def __init__(self, sessions, **kwargs):
        super().__init__(answers=drain_answers(), **kwargs)
        self.sessions = [dict(session) for session in sessions]
        self.self_pid = 1
        for session in self.sessions:
            session["alive"] = True

    def query(self, sql, params=()):
        if "pg_terminate_backend" in sql:
            self.queries.append((sql, tuple(params)))
            if self.timeline is not None:
                self.timeline.append(("pg-query", sql))
            managed_dbs = list(params[0]) if params else []
            managed_roles = list(params[1]) if len(params) > 1 else []
            scoped = (
                "datname = ANY(%s)" in sql
                and "usename = ANY(%s)" in sql
                and "pid <> pg_backend_pid()" in sql
                and "<> ALL" not in sql
                and " IN (" not in sql
            )
            rows = []
            exclude_self = "pid <> pg_backend_pid()" in sql
            for session in self.sessions:
                if not session["alive"]:
                    continue
                if exclude_self and session["pid"] == self.self_pid:
                    continue
                if scoped:
                    hit = session["datname"] in managed_dbs and session["usename"] in managed_roles
                elif "<> ALL" in sql:
                    hit = session["datname"] not in managed_dbs
                elif "usename = ANY(%s)" not in sql:
                    hit = session["datname"] in managed_dbs
                else:
                    hit = True
                if hit:
                    session["alive"] = False
                    rows.append({"pid": session["pid"], "pg_terminate_backend": True})
            return rows
        if "FROM pg_stat_activity" in sql and "pid = ANY" not in sql and "application_name = %s" not in sql:
            self.queries.append((sql, tuple(params)))
            if self.timeline is not None:
                self.timeline.append(("pg-query", sql))
            managed = list(params[0]) if params else []
            rows = []
            for session in self.sessions:
                if not session["alive"] or session["pid"] == self.self_pid:
                    continue
                if session["datname"] in managed:
                    rows.append({
                        "pid": session["pid"],
                        "usename": session["usename"],
                        "datname": session["datname"],
                        "backend_type": "client backend",
                        "application_name": session.get("application_name") or "psql",
                        "backend_start": session.get("backend_start") or "2026-12-17T00:00:00Z",
                    })
            return rows
        return super().query(sql, params)



class RestoreDrainTests(unittest.TestCase):
    def test_replay_restores_only_recorded_role_grants(self):
        pg = FakePg()
        state = {"apply_order": ["project"], "preimage": {
            "project": {"public_connect": False, "role_connect": {"mega2_app": True, "reader": False}},
        }}
        br.restore_external_pg_lock_state(pg, state)
        self.assertEqual(pg.executed, [
            "REVOKE CONNECT ON DATABASE project FROM PUBLIC",
            'GRANT CONNECT ON DATABASE "project" TO "mega2_app"',
        ])

    def test_dl134_restore_cli_entry_stays_closed(self):
        from deploy_local.py import app

        self.assertEqual(app.GATES["RESTORE_NOT_YET_ENABLED"].unlock, 136)
        with mock.patch.object(br, "RESTORE_CLI_OPEN", False):
            self.assertIs(br.RESTORE_CLI_OPEN, False)
            self.assertEqual(br.gate_refusal_code("restore"), "RESTORE_NOT_YET_ENABLED")
            err = io.StringIO()
            helper = br.restore_cli(["restore", "--confirm-destroy", "/nonexistent.tar.gz"], err=err)
            self.assertEqual(helper, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "RESTORE_NOT_YET_ENABLED")
        self.assertTrue(br.RESTORE_CLI_OPEN)
        self.assertIsNone(br.gate_refusal_code("restore"))

        root = Path(__file__).resolve().parents[2]
        script = root / "deploy-local.sh"
        with tempfile.TemporaryDirectory() as tmp:
            env = _cli_env(tmp)
            bare = subprocess.run(
                [str(script), "--non-interactive", "restore"],
                cwd=root, env=env, capture_output=True, text=True,
            )
            self.assertEqual(bare.returncode, 2, bare.stderr)
            self.assertEqual(json.loads(bare.stderr)["error"]["code"], "CONFIRM_DESTROY_REQUIRED")
            missing = subprocess.run(
                [str(script), "--non-interactive", "restore", "--confirm-destroy"],
                cwd=root, env=env, capture_output=True, text=True,
            )
            self.assertEqual(missing.returncode, 2, missing.stderr)
            self.assertEqual(json.loads(missing.stderr)["error"]["code"], "RESTORE_ARCHIVE_MISSING")
            archive = subprocess.run(
                [str(script), "--non-interactive", "restore", "--confirm-destroy", "/nonexistent.tar.gz"],
                cwd=root, env=env, capture_output=True, text=True,
            )
            self.assertEqual(archive.returncode, 2, archive.stderr)
            self.assertEqual(json.loads(archive.stderr)["error"]["code"], "RESTORE_ARCHIVE_MISSING")

    def test_dl134_drain_stops_every_existing_service(self):
        with tempfile.TemporaryDirectory() as tmp:
            timeline = []
            fence, docker = prepare_drain(tmp, "tx-stop", names=("mega2", "rustfs"), absent=("megaui-next",))
            docker.containers["megaui-next"] = container_doc("megaui-next")
            docker.timeline = timeline
            pg = FakePg(answers=drain_answers(), timeline=timeline)
            before = json.loads(br.restore_fence_state_path(tmp).read_text(encoding="utf-8"))
            report = drain(docker, pg, fence, tmp, "tx-stop", unrelated_db="other")
            self.assertEqual(sorted(report["stopped"]), ["mega2", "rustfs"])
            self.assertNotIn("megaui-next", report["stopped"])
            for name in ("mega2", "rustfs"):
                self.assertFalse(docker.containers[name]["State"]["Running"])
                self.assertEqual(docker.containers[name]["State"]["Status"], "exited")
                self.assertEqual(docker.containers[name]["HostConfig"]["RestartPolicy"]["Name"], "no")
            self.assertTrue(docker.containers["megaui-next"]["State"]["Running"])
            stop_calls = [call for call in docker.calls if call[0] in ("update", "stop")]
            self.assertEqual([call[0] for call in stop_calls], [
                "update", "stop", "update", "stop",
            ])
            self.assertFalse(any(call[-1] == "megaui-next" for call in stop_calls))
            kinds = []
            for event in timeline:
                if event[0] == "docker" and event[1] in ("update", "stop", "inspect"):
                    kinds.append(event[1])
                elif event[0] == "pg-query" and "pg_terminate_backend" in event[1]:
                    kinds.append("terminate")
            self.assertLess(max(i for i, kind in enumerate(kinds) if kind == "inspect"), kinds.index("terminate"))
            fence_path = br.restore_fence_state_path(tmp)
            stored = json.loads(fence_path.read_text(encoding="utf-8"))
            self.assertEqual(stored["external_pg_lock_state"]["preimage"], before["external_pg_lock_state"]["preimage"])
            self.assertEqual(report["lock"]["preimage"], before["external_pg_lock_state"]["preimage"])

        with tempfile.TemporaryDirectory() as tmp:
            fence, docker = prepare_drain(tmp, "tx-omit", names=("mega2", "rustfs"), absent=("megaui-next",))
            del fence["services"]["rustfs"]
            pg = FakePg(answers=drain_answers())
            with self.assertRaises(br.BackupError) as omitted:
                drain(docker, pg, fence, tmp, "tx-omit")
            self.assertEqual(omitted.exception.code, "RESTORE_FENCE_STATE_SCHEMA")
            self.assertEqual(pg.executed, [])
            self.assertTrue(docker.containers["rustfs"]["State"]["Running"])

    def test_dl134_drain_terminates_only_the_managed_sessions(self):
        with tempfile.TemporaryDirectory() as tmp:
            fence, docker = prepare_drain(tmp, "tx-term", names=("mega2",), absent=())
            pg = ScopePg([
                {"pid": 201, "datname": "project", "usename": "mega2_app"},
                {"pid": 202, "datname": "project", "usename": "mega2_app"},
                {"pid": 301, "datname": "other", "usename": "other_app"},
                {"pid": 302, "datname": "project", "usename": "postgres"},
                {"pid": 1, "datname": "project", "usename": "mega2_app"},
            ])
            with mock.patch.object(br.time, "sleep", return_value=None):
                with self.assertRaises(br.BackupError) as leftover:
                    drain(docker, pg, fence, tmp, "tx-term", unrelated_db="other")
            self.assertEqual(leftover.exception.code, "RESTORE_WRITERS_PRESENT")
            drain_queries = [
                (sql, params) for sql, params in pg.queries if "pg_terminate_backend" in sql
            ]
            self.assertEqual(len(drain_queries), 1)
            sql, params = drain_queries[0]
            self.assertIn("datname = ANY(%s)", sql)
            self.assertIn("usename = ANY(%s)", sql)
            self.assertIn("pid <> pg_backend_pid()", sql)
            self.assertIn("SELECT pid, pg_terminate_backend(pid)", sql)
            self.assertNotIn("<> ALL", sql)
            self.assertNotIn(" IN (", sql)
            self.assertEqual(params, (["project", "mega2"], ["mega2_app"]))
            alive = {session["pid"]: session["alive"] for session in pg.sessions}
            self.assertFalse(alive[201])
            self.assertFalse(alive[202])
            self.assertTrue(alive[301])
            self.assertTrue(alive[302])
            self.assertTrue(alive[1])

        with tempfile.TemporaryDirectory() as tmp:
            fence, docker = prepare_drain(tmp, "tx-term-ok", names=("mega2",), absent=())
            pg = ScopePg([
                {"pid": 201, "datname": "project", "usename": "mega2_app"},
                {"pid": 301, "datname": "other", "usename": "other_app"},
                {"pid": 1, "datname": "project", "usename": "mega2_app"},
            ])
            report = drain(docker, pg, fence, tmp, "tx-term-ok", unrelated_db="other")
            self.assertEqual(report["terminated"], [201])
            self.assertEqual(report["terminated_count"], 1)
            alive = {session["pid"]: session["alive"] for session in pg.sessions}
            self.assertFalse(alive[201])
            self.assertTrue(alive[301])
            self.assertTrue(alive[1])
            self.assertEqual(report["backends"], [])

        with tempfile.TemporaryDirectory() as tmp:
            fence, docker = prepare_drain(tmp, "tx-evidence", names=("mega2",), absent=())
            bad = FakePg(answers=drain_answers())
            bad.answers[1] = ("pg_terminate_backend", [{"pg_terminate_backend": True}])
            with self.assertRaises(br.BackupError) as evidence:
                drain(docker, bad, fence, tmp, "tx-evidence", unrelated_db="other")
            self.assertEqual(evidence.exception.code, "RESTORE_TERMINATE_EVIDENCE")

        with tempfile.TemporaryDirectory() as tmp:
            fence, docker = prepare_drain(tmp, "tx-bool", names=("mega2",), absent=())
            typed = FakePg(answers=drain_answers())
            typed.answers[1] = ("pg_terminate_backend", [{"pid": 201, "pg_terminate_backend": "yes"}])
            with self.assertRaises(br.BackupError) as boolean:
                drain(docker, typed, fence, tmp, "tx-bool", unrelated_db="other")
            self.assertEqual(boolean.exception.code, "RESTORE_TERMINATE_EVIDENCE")

        with tempfile.TemporaryDirectory() as tmp:
            fence, docker = prepare_drain(tmp, "tx-gone", names=("mega2",), absent=())
            gone = FakePg(answers=drain_answers())
            gone.answers[1] = ("pg_terminate_backend", [{"pid": 201, "pg_terminate_backend": False}])
            report = drain(docker, gone, fence, tmp, "tx-gone", unrelated_db="other")
            self.assertEqual(report["already_gone"], [201])
            self.assertEqual(report["backends"], [])

        self.assertTrue(br._restore_drain_sql_is_scoped(br.RESTORE_DRAIN_SQL))
        self.assertFalse(br._restore_drain_sql_is_scoped(br.RESTORE_DRAIN_SQL.replace("usename = ANY(%s)", "usename = 'x'")))
        self.assertEqual(br.DRAIN_SQL, (
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = ANY(%s) AND pid <> pg_backend_pid() AND usename = ANY(%s)"
        ))

    def test_dl134_drain_barrier_failures_sum_to_zero(self):
        self.assertEqual(br.barrier_failure_count({
            "mega2": {"running": False, "restart_policy": "no", "status": "exited"},
        }), 0)
        self.assertEqual(br.barrier_failure_count({
            "mega2": {"running": False, "restart_policy": "unless-stopped", "status": "exited"},
        }), 1)
        self.assertEqual(br.barrier_failure_count({
            "mega2": {"running": True, "restart_policy": "no", "status": "exited"},
        }), 1)
        self.assertEqual(br.barrier_failure_count({
            "mega2": {"running": False, "restart_policy": "no", "status": "restarting"},
        }), 1)

        with tempfile.TemporaryDirectory() as tmp:
            fence, docker = prepare_drain(tmp, "tx-barrier", names=("mega2", "rustfs"), absent=("megaui-next",))
            pg = FakePg(answers=drain_answers())
            report = drain(docker, pg, fence, tmp, "tx-barrier", unrelated_db="other")
            self.assertEqual(report["barrier_failures"], 0)
            self.assertEqual(br.barrier_failure_count(report["barrier"]), 0)
            self.assertEqual(sorted(report["barrier"]), ["mega2", "rustfs"])
            for name in ("mega2", "rustfs"):
                self.assertEqual(
                    report["barrier"][name],
                    {"running": False, "restart_policy": "no", "status": "exited"},
                )
                self.assertIs(report["barrier"][name]["running"], False)
                self.assertEqual(sorted(report["barrier"][name]), sorted(br.RESTORE_BARRIER_FIELDS))

        with tempfile.TemporaryDirectory() as tmp:
            fence, docker = prepare_drain(tmp, "tx-open", names=("mega2",), absent=())
            docker.stop_ineffective.add("mega2")
            pg = FakePg(answers=drain_answers())
            with self.assertRaises(br.BackupError) as opened:
                drain(docker, pg, fence, tmp, "tx-open", unrelated_db="other")
            self.assertEqual(opened.exception.code, "RESTORE_BARRIER_OPEN")
            self.assertFalse(any("pg_terminate_backend" in sql for sql, _params in pg.queries))

        with tempfile.TemporaryDirectory() as tmp:
            fence, docker = prepare_drain(tmp, "tx-policy", names=("mega2",), absent=())
            docker.inspect_patch["mega2"] = {"drop_restart": True}
            pg = FakePg(answers=drain_answers())
            with self.assertRaises(br.BackupError) as policy:
                drain(docker, pg, fence, tmp, "tx-policy", unrelated_db="other")
            self.assertEqual(policy.exception.code, "RESTORE_BARRIER_EVIDENCE")
            self.assertFalse(any("pg_terminate_backend" in sql for sql, _params in pg.queries))

        with tempfile.TemporaryDirectory() as tmp:
            fence, docker = prepare_drain(tmp, "tx-running", names=("mega2",), absent=())
            docker.inspect_patch["mega2"] = {"drop_running": True}
            with self.assertRaises(br.BackupError) as missing:
                br.drain_managed_services(docker, fence)
            self.assertEqual(missing.exception.code, "RESTORE_BARRIER_EVIDENCE")


class Dl134R4AdditionalTests(unittest.TestCase):
    def test_dl134_container_swap_is_refused_before_update_or_terminate(self):
        with tempfile.TemporaryDirectory() as tmp:
            fence, docker = prepare_drain(tmp, "tx-swap", names=("mega2",))
            pg = FakePg(answers=drain_answers())
            execute = pg.execute
            swapped = {"done": False}

            def swap(sql, params=()):
                if not swapped["done"]:
                    old = docker.containers.pop("mega2")
                    old["Name"] = "/old"
                    docker.containers["old"] = old
                    docker.containers["mega2"] = container_doc("mega2")
                    docker.containers["mega2"]["Id"] = "cid-new"
                    swapped["done"] = True
                return execute(sql, params)

            pg.execute = swap
            with self.assertRaises(br.BackupError) as caught:
                drain(docker, pg, fence, tmp, "tx-swap", unrelated_db="other")
            self.assertEqual(caught.exception.code, "RESTORE_CONTAINER_MISMATCH")
            self.assertTrue(docker.containers["old"]["State"]["Running"])
            self.assertTrue(docker.containers["mega2"]["State"]["Running"])
            self.assertFalse(any("pg_terminate_backend" in sql for sql, _params in pg.queries))

    def test_dl134_update_ineffective_opens_barrier(self):
        with tempfile.TemporaryDirectory() as tmp:
            fence, docker = prepare_drain(tmp, "tx-update", names=("mega2",))
            docker.update_ineffective.add("mega2")
            pg = FakePg(answers=drain_answers())
            with self.assertRaises(br.BackupError) as caught:
                drain(docker, pg, fence, tmp, "tx-update", unrelated_db="other")
            self.assertEqual(caught.exception.code, "RESTORE_BARRIER_OPEN")
            self.assertFalse(any("pg_terminate_backend" in sql for sql, _params in pg.queries))

    def test_dl134_running_true_alone_opens_barrier(self):
        with tempfile.TemporaryDirectory() as tmp:
            fence, docker = prepare_drain(tmp, "tx-running", names=("mega2",))
            docker.inspect_patch["mega2"] = {"running": True}
            pg = FakePg(answers=drain_answers())
            with self.assertRaises(br.BackupError) as caught:
                drain(docker, pg, fence, tmp, "tx-running", unrelated_db="other")
            self.assertEqual(caught.exception.code, "RESTORE_BARRIER_OPEN")
            self.assertFalse(any("pg_terminate_backend" in sql for sql, _params in pg.queries))

    def test_dl134_status_not_exited_alone_opens_barrier(self):
        with tempfile.TemporaryDirectory() as tmp:
            fence, docker = prepare_drain(tmp, "tx-status", names=("mega2",))
            docker.inspect_patch["mega2"] = {"status": "restarting"}
            pg = FakePg(answers=drain_answers())
            with self.assertRaises(br.BackupError) as caught:
                drain(docker, pg, fence, tmp, "tx-status", unrelated_db="other")
            self.assertEqual(caught.exception.code, "RESTORE_BARRIER_OPEN")
            self.assertFalse(any("pg_terminate_backend" in sql for sql, _params in pg.queries))

    def test_dl134_malformed_inspect_is_structured(self):
        with tempfile.TemporaryDirectory() as tmp:
            fence, docker = prepare_drain(tmp, "tx-malformed", names=("mega2",))
            for payload in ("[]", "not json", ""):
                original = docker.run

                def bad(argv, payload=payload):
                    if argv and argv[0] == "inspect":
                        return 0, payload, ""
                    return original(argv)

                docker.run = bad
                with self.assertRaises(br.BackupError) as caught:
                    br.drain_managed_services(docker, fence)
                self.assertEqual(caught.exception.code, "RESTORE_BARRIER_EVIDENCE")
                docker.run = original


class RecordedRuntimeTests(unittest.TestCase):
    """Recovery must reproduce what Docker recorded, in Compose syntax."""

    def test_healthcheck_nanoseconds_become_compose_durations(self):
        self.assertEqual(
            [br.compose_duration(value) for value in (30000000000, 1500000000, 2500, 7, 0, None, True)],
            ["30s", "1500ms", "2500ns", "7ns", None, None, None],
        )
        health = {"Test": ["CMD", "true"], "Interval": 30000000000, "Timeout": 1500000000,
                  "StartPeriod": 0, "Retries": 3}
        self.assertEqual(
            br._recovery_healthcheck({"Healthcheck": health}),
            {"test": ["CMD", "true"], "interval": "30s", "timeout": "1500ms", "retries": 3},
        )
        self.assertIn("      interval: 30s", br._healthcheck_lines(health))
        self.assertIn("      timeout: 1500ms", br._healthcheck_lines(health))

    def restore(self, honoured):
        raw = {
            "Name": "/mega2", "Id": "cid-1", "Image": "sha256:" + "a" * 64,
            "Config": {"Image": "mega2:x", "Labels": {br.COMPOSE_SERVICE_LABEL: "mega2"}},
            "State": {"Running": False, "Status": "exited"},
            "HostConfig": {"RestartPolicy": {"Name": "no", "MaximumRetryCount": 0}},
        }
        calls = []

        class Docker:
            def run(self, argv):
                calls.append(list(argv))
                if argv[0] == "inspect":
                    return 0, json.dumps([raw]), ""
                if argv[:2] == ["image", "inspect"]:
                    return 0, json.dumps([{"Id": raw["Image"], "RepoDigests": []}]), ""
                if argv[0] == "update":
                    name, _sep, retry = argv[1].split("=", 1)[1].partition(":")
                    raw["HostConfig"]["RestartPolicy"] = {
                        "Name": name, "MaximumRetryCount": int(retry or 0) if honoured else 0,
                    }
                if argv[0] == "start":
                    raw["State"] = {"Running": True, "Status": "running"}
                return 0, "", ""

        snapshot = {"restart_policy": "on-failure", "max_retry_count": 5, "was_running": True}
        return br._restore_recorded_runtime(Docker(), "mega2", snapshot), calls

    def test_retry_limit_is_restored_and_verified(self):
        result, calls = self.restore(True)
        self.assertEqual(result, {"restart_policy": "on-failure", "running": True})
        self.assertIn(["update", "--restart=on-failure:5", "mega2"], calls)
        with self.assertRaises(br.BackupError) as caught:
            self.restore(False)
        self.assertEqual(caught.exception.code, "ROLLBACK_RESTART_POLICY_FAILED")
        self.assertIn("retry limit is 0, recorded 5", str(caught.exception))
