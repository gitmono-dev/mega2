"""DL-47: verify-clone isolation and pre-cutover failure recovery."""
import hashlib
import io
import json
import os
import re
import stat
import sys
import tarfile
import subprocess
import tempfile
import time
import unittest
import urllib.parse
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
        "Config": {"Labels": {br.COMPOSE_SERVICE_LABEL: name}, "Image": "mega2:" + name, "Env": ["MEGA_MODE=clone"], "Cmd": ["service", "http"]},
        "RepoDigests": ["mega2@sha256:" + "c" * 64],
        "rollback_tag": "mega2-rollback/mega2/%s:tx-seed" % name,
        "rendered_compose_sha256": "d" * 64,
        "State": {
            "Status": "running" if running else "exited",
            "Running": running,
            "ExitCode": 0,
            "StartedAt": "2026-12-17T00:00:00Z",
        },
        "HostConfig": {
            "RestartPolicy": {"Name": policy, "MaximumRetryCount": 0},
            "NetworkMode": "mega2_default",
        },
        "Mounts": [{"Source": "/srv/" + name, "Destination": "/var/lib/" + name}],
        "RestartCount": 0,
    }


class CloneServer:
    """The clone's disposable PostgreSQL, bucket and core, seen through `docker`."""

    CONTAINER = "clone-postgres-id"
    ADDRESS = "172.31.0.2"

    def __init__(self):
        self.contents = {}
        self.loaded = {}
        self.buckets = 0
        self.sessions = 1
        self.http = None

    def reply(self, argv, input=None):
        """Answer the clone-only commands; None leaves the command to the fake."""
        if argv[0] == "compose":
            if "down" in argv:
                self.contents.clear()
            if "ps" in argv and "-q" in argv and "-a" not in argv:
                return 0, "clone-%s-id\n" % argv[-1], ""
            if "run" in argv:
                self.buckets += 1
                return 0, "", ""
            if "exec" in argv:
                headers = [argv[i + 1].split(": ", 1) for i, item in enumerate(argv) if item == "-H"]
                answer = self.http("GET", argv[-1], dict(headers), None)
                return 0, "HTTP/1.1 %d X\r\nContent-Type: text/plain\r\n\r\n%s" % (
                    answer["status"], answer["body"].decode("utf-8")), ""
            return None
        if argv[:2] == ["inspect", self.CONTAINER]:
            networks = {"mega2-verify-clone-" + token: {"IPAddress": self.ADDRESS} for token in ("t1", "tx-full")}
            return 0, json.dumps([{"Id": self.CONTAINER, "NetworkSettings": {"Networks": networks}}]), ""
        if argv[0] != "exec" or self.CONTAINER not in argv:
            return None
        program = argv[argv.index(self.CONTAINER) + 1:]
        if program[0] == "createdb":
            self.contents[program[-1]] = b""
        elif program[0] == "psql" and "-tAc" in program:
            sql, database = program[-1], program[program.index("-d") + 1]
            if sql == br.TRIAL_CONTENT_SQL:
                return 0, "1\n" if self.contents[database] else "0\n", ""
            if sql == br.CLONE_SESSION_SQL:
                return 0, "%d\n" % self.sessions, ""
            return 0, "".join(name + "\n" for name in ["postgres"] + sorted(self.contents)), ""
        elif program[0] == "psql":
            database = program[program.index("-d") + 1]
            self.contents[database] = self.loaded[database] = input.read()
        return 0, "", ""


class FakeDocker:
    """Records every argv; container state follows update/stop/start/tag."""

    def __init__(
        self,
        containers=None,
        images=None,
        missing_images=(),
        stop_ineffective=(),
        down_fails=False,
        up_fails=False,
        ps_requires_file=True,
        ready_after=0,
        events=None,
    ):
        self.containers = {name: json.loads(json.dumps(doc)) for name, doc in (containers or {}).items()}
        self.images = set(images or ())
        self.missing_images = set(missing_images)
        self.stop_ineffective = set(stop_ineffective)
        self.down_fails = down_fails
        self.up_fails = up_fails
        self.ps_requires_file = ps_requires_file
        self.ready_after = ready_after
        self.ps_calls = 0
        self.tags = {}
        self.calls = []
        self.started = []
        self.running_services = set()
        self.events = events if events is not None else []
        self.clone = CloneServer()

    def run(self, argv, *, input=None):
        argv = [str(part) for part in argv]
        self.calls.append(argv)
        special = self.clone.reply(argv, input)
        if special is not None:
            return special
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
                self.events.append("UP " + argv[-1])
                if self.up_fails:
                    return 1, "", "failed"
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
                if self.ps_requires_file and "-f" not in argv:
                    return 1, "", "no configuration file"
                self.ps_calls += 1
                if self.ps_calls <= self.ready_after:
                    return 0, "", ""
                return 0, "\n".join(sorted(self.running_services)), ""
            if "down" in argv:
                if "-f" not in argv:
                    return 1, "", "no configuration file"
                if self.down_fails:
                    return 1, "", "busy"
                self.running_services.clear()
            return 0, "", ""
        if command in ("volume", "rm", "run", "exec"):
            return 0, "", ""
        return 1, "", "unsupported command: %s" % command


class FakePg:
    """Answers by SQL substring and records every statement."""

    def __init__(self, answers=None, default=(), events=None):
        self.answers = list(answers or [])
        self.default = list(default)
        self.queries = []
        self.executed = []
        self.events = events if events is not None else []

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
        self.events.append(sql)
        return 1


CLONE_IMAGES = {
    "mega2": "sha256:1111111111111111111111111111111111111111111111111111111111111111",
    "rustfs": "sha256:2222222222222222222222222222222222222222222222222222222222222222",
}
CLONE_RUN_IMAGES = {
    **CLONE_IMAGES,
    "postgres": "sha256:" + "3" * 64,
    "redis": "sha256:" + "4" * 64,
}
CLONE_DUMP = b"-- PostgreSQL database dump\nCREATE TABLE t (a int);\n"
CLONE_LOCK = {
    "apply_order": ["project", "mega2", "postgres"],
    "mechanism": "revoke_connect",
    "maintenance_db": "postgres",
    "preimage": {
        "project": {"datacl": None, "public_connect": True},
        "mega2": {"datacl": "{=c/mega2}", "public_connect": False},
        "postgres": {"datacl": None, "public_connect": True},
    },
    "revoked": True,
}


def pkt(line):
    payload = line.encode("utf-8") + b"\n"
    return ("%04x" % (len(payload) + 4)).encode("ascii") + payload


def advertisement():
    body = pkt("version 2") + pkt("ls-refs") + pkt("fetch=shallow")
    return body + b"0000"


class CloneTransport:
    """Read-only HTTP double for the clone; records every request method."""

    def __init__(self, health=200):
        self.health = health
        self.requests = []

    def __call__(self, method, url, headers, body):
        self.requests.append((method, url))
        path = "/" + url.split("://", 1)[-1].split("/", 1)[1]
        if path in ("/api/v1/health", "/api/v1/status"):
            return {"status": self.health, "body": b"{}"}
        if path == "/api/openapi.json":
            return {"status": 200, "body": json.dumps({"openapi": "3.0.1", "paths": {}}).encode("utf-8")}
        if path.startswith("/api/v1/repos"):
            return {"status": 200, "body": json.dumps({"items": []}).encode("utf-8")}
        if path.endswith("/project.git/info/refs?service=git-upload-pack"):
            return {"status": 200, "body": advertisement()}
        return {"status": 404, "body": b"{}"}


def clone_plan(**overrides):
    plan = {
        "mode": "megaui",
        "access": "local",
        "features": {"traces": False, "oci": True, "artifacts": True},
        "targets": {"core": "http://127.0.0.1:9000"},
        "auth": {"token": "fixture-token"},
        "project": "project",
        "scope_prefix": "dltest-",
    }
    plan.update(overrides)
    return plan


def write_promotable(root):
    payload = Path(root) / "promotable" / "var-lib-mega2"
    payload.mkdir(parents=True, exist_ok=True)
    (payload / "marker.bin").write_bytes(b"promotable-bytes")
    return Path(root) / "promotable"


def clone_docker(**kwargs):
    return FakeDocker(
        containers={name: container_doc(name, image_id=image) for name, image in CLONE_IMAGES.items()},
        images=set(CLONE_RUN_IMAGES.values()),
        **kwargs
    )


def clone_archive(root):
    """The restored archive; its dump is the only data the clone may serve."""
    path = Path(root) / "promotable" / "restore.tar.gz"
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    if not path.exists():
        br.write_archive(path, [{"name": "pg/mega2.export", "data": CLONE_DUMP, "mode": 0o600}])
    return path


def outbox_row(row_id, state, lease_epoch=0, attempt_count=0, updated_at="t0"):
    return {
        "id": row_id,
        "state": state,
        "lease_epoch": lease_epoch,
        "attempt_count": attempt_count,
        "updated_at": updated_at,
    }


class CloneOutbox:
    """`cl_webhook_outbox` double that rejects unknown columns such as `status`."""

    def __init__(self, rows, events=None, fail_first=False, mutate_on_down=None):
        self.rows = rows if callable(rows) else list(rows)
        self.reads = 0
        self.events = events if events is not None else []
        self.fail_first = fail_first
        self.mutate_on_down = mutate_on_down
        self.queries = []

    def query(self, sql, params=()):
        self.queries.append(sql)
        if "cl_webhook_outbox" not in sql:
            return []
        if "status" in sql.split():
            raise AssertionError("cl_webhook_outbox has no status column")
        for field in ("id", "state", "lease_epoch", "attempt_count", "updated_at"):
            if field not in sql:
                raise AssertionError("outbox query omitted " + field)
        if self.fail_first and self.reads == 0:
            self.reads += 1
            raise RuntimeError("outbox read failed")
        self.reads += 1
        rows = self.rows(self.reads) if callable(self.rows) else self.rows
        return [dict(row) for row in rows]


def cutover_fence(docker, authority_root, tx_id, containers, lock=None, expected=None):
    fence = br.restore_fence_document(
        tx_id,
        containers,
        lock if lock is not None else CLONE_LOCK,
        expected_services=expected or [item["Name"].lstrip("/") for item in containers],
    )
    br.tag_restore_containers(docker, fence, tx_id)
    br.write_restore_rollback_compose(authority_root, fence, tx_id)
    br.open_restore_fence_state(authority_root, fence)
    return fence


def run_clone(tmp, docker=None, transport=None, pg=None, token="t1", **kwargs):
    write_promotable(tmp)
    return br.verify_clone(
        docker or clone_docker(),
        work_root=tmp,
        images=CLONE_RUN_IMAGES,
        archive_path=clone_archive(tmp),
        promotable_root=Path(tmp) / "promotable",
        plan=clone_plan(),
        transport=transport or CloneTransport(),
        pg=pg if pg is not None else CloneOutbox([outbox_row(1, "pending"), outbox_row(2, "sent")]),
        token=token,
        ready_interval=0,
        **kwargs
    )


class VerifyCloneTests(unittest.TestCase):
    def test_dl47_clone_runs_on_an_internal_network_without_notifications(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = clone_docker()
            report = run_clone(tmp, docker=docker, token="t1")
            self.assertEqual(report["network"]["internal"], True)
            self.assertEqual(report["network"]["name"], "mega2-verify-clone-t1")
            self.assertEqual(report["notifications"], br.CLONE_NOTIFY_ENV)
            self.assertEqual(report["notifications"]["MEGA_NOTIFICATION__ENABLED"], "false")
            self.assertNotIn("MEGA_WEBHOOKS_ENABLED", report["notifications"])
            self.assertNotIn("MEGA_WEBHOOK_OUTBOX_WORKER", report["notifications"])
            self.assertEqual(report["services"], ["mega2", "postgres", "redis", "rustfs"])
            self.assertTrue(report["ready"])
            compose_text = report["compose_document"]
            self.assertIn("internal: true", compose_text)
            self.assertIn("MEGA_NOTIFICATION__ENABLED", compose_text)
            self.assertIn("var-lib-mega2", compose_text)
            self.assertNotIn(":latest", compose_text)
            self.assertNotIn("MEGA_WEBHOOK_OUTBOX_WORKER", compose_text)
            self.assertEqual(br.clone_service_environment({"A": "1"})["A"], "1")
            self.assertTrue(report["temp_stack_removed"])

    def test_dl47_clone_runs_the_core_read_only_probes(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = CloneTransport()
            report = run_clone(tmp, transport=transport, token="t2")
            cases = [item["case"] for item in report["probes"]]
            self.assertEqual(cases, ["http.health", "http.openapi", "api.repos", "git.capabilities"])
            self.assertTrue(all(item["status"] == "pass" for item in report["probes"]))
            self.assertTrue(transport.requests)
            target = report["clone_target"]
            self.assertNotEqual(target, "http://127.0.0.1:9000")
            self.assertFalse(target.endswith(":9000"))
            for method, url in transport.requests:
                self.assertIn(method, ("GET", "HEAD", "OPTIONS"))
                self.assertTrue(url.startswith(target), url)
                self.assertNotIn("127.0.0.1:9000", url)
            self.assertEqual(transport.requests[0][1], target + "/api/v1/status")
            self.assertEqual(ro.clone_probe_names(), list(ro.CLONE_CORE_PROBES))

    def test_dl47_clone_refuses_a_live_or_unrelated_probe_target(self):
        with self.assertRaises(ro.ProbeError) as live:
            ro.clone_core_probes(clone_plan(), CloneTransport())
        self.assertEqual(live.exception.code, "CLONE_LIVE_TARGET")
        with self.assertRaises(br.BackupError) as missing:
            br.run_clone_probes(clone_plan(), CloneTransport(), clone_target="")
        self.assertEqual(missing.exception.code, "CLONE_TARGET_MISSING")
        with self.assertRaises(br.BackupError) as empty:
            br.run_clone_probes(
                clone_plan(), CloneTransport(), probes=lambda *_: [],
                clone_target="http://127.0.0.1:19001",
            )
        self.assertEqual(empty.exception.code, "CLONE_PROBES_INCOMPLETE")
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(br.BackupError) as unchecked:
                write_promotable(tmp)
                br.verify_clone(
                    clone_docker(), work_root=tmp, images=CLONE_RUN_IMAGES, archive_path=clone_archive(tmp),
                    promotable_root=Path(tmp) / "promotable",
                    plan=clone_plan(), transport=CloneTransport(), pg=None, token="tnone",
                    ready_interval=0,
                )
            self.assertEqual(unchecked.exception.code, "CLONE_OUTBOX_UNCHECKED")

    def test_dl47_clone_keeps_cl_webhook_outbox_status_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            outbox = CloneOutbox([outbox_row(1, "pending"), outbox_row(2, "sent")])
            report = run_clone(tmp, pg=outbox, token="t3")
            self.assertTrue(report["outbox_unchanged"])
            self.assertGreaterEqual(outbox.reads, 2)
            self.assertTrue(all("state" in sql and "status" not in sql.split() for sql in outbox.queries))
            mutating = CloneOutbox(
                lambda reads: [outbox_row(1, "pending"), outbox_row(2, "sent")]
                if reads == 1 else [outbox_row(1, "leased", lease_epoch=1), outbox_row(2, "sent")]
            )
            with self.assertRaises(br.BackupError) as caught:
                run_clone(tmp, pg=mutating, token="t4")
            self.assertEqual(caught.exception.code, "CLONE_OUTBOX_MUTATED")

    def test_dl47_failed_clone_failure_cleans_the_temporary_clone(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = clone_docker()
            transport = CloneTransport(health=503)
            with self.assertRaises(br.BackupError) as caught:
                run_clone(tmp, docker=docker, transport=transport, token="t5")
            self.assertEqual(caught.exception.code, "CLONE_NOT_READY")
            down = [call for call in docker.calls if call[0] == "compose" and "down" in call]
            self.assertEqual(len(down), 1)
            self.assertIn("-v", down[0])
            self.assertIn("-f", down[0])
            self.assertEqual(docker.running_services, set())
            leftovers = [p.name for p in Path(tmp).iterdir() if p.name != "promotable"]
            self.assertEqual(sorted(leftovers), [])

    def test_dl47_failed_cleanup_keeps_the_retry_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = clone_docker(down_fails=True)
            with self.assertRaises(br.BackupError) as caught:
                run_clone(tmp, docker=docker, token="tdown")
            self.assertEqual(caught.exception.code, "CLONE_CLEANUP_FAILED")
            self.assertTrue((Path(tmp) / "verify-clone-tdown.yml").is_file())
            self.assertTrue((Path(tmp) / br.CLONE_OWNER_NAME).is_file())
            self.assertTrue(docker.running_services)

    def test_dl47_outbox_read_failure_still_cleans_the_clone_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = clone_docker()
            outbox = CloneOutbox([outbox_row(1, "pending")], fail_first=True)
            with self.assertRaises(RuntimeError):
                run_clone(tmp, docker=docker, pg=outbox, token="tread")
            self.assertFalse((Path(tmp) / "verify-clone-tread.yml").exists())
            self.assertEqual(docker.running_services, set())

    def test_dl47_clone_ownership_is_exclusive_and_readiness_uses_the_compose_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_promotable(tmp)
            first = clone_docker(ready_after=2)
            report = br.verify_clone(
                first, work_root=tmp, images=CLONE_RUN_IMAGES, archive_path=clone_archive(tmp),
                promotable_root=Path(tmp) / "promotable",
                plan=clone_plan(), transport=CloneTransport(),
                pg=CloneOutbox([outbox_row(1, "pending")]),
                token="ready", ready_interval=0, ready_attempts=5,
            )
            self.assertTrue(report["ready"])
            ps_calls = [call for call in first.calls if call[0] == "compose" and "ps" in call]
            self.assertGreaterEqual(len(ps_calls), 3)
            for call in ps_calls:
                self.assertIn("-f", call)
            (Path(tmp) / br.CLONE_OWNER_NAME).write_text(
                json.dumps({"token": "held", "clone_project": "dltest-verify-clone-held"}) + "\n",
                encoding="utf-8",
            )
            with self.assertRaises(br.BackupError) as caught:
                br.verify_clone(
                    clone_docker(), work_root=tmp, images=CLONE_RUN_IMAGES, archive_path=clone_archive(tmp),
                    promotable_root=Path(tmp) / "promotable",
                    plan=clone_plan(), transport=CloneTransport(),
                    pg=CloneOutbox([outbox_row(1, "pending")]),
                    token="other", ready_interval=0,
                )
            self.assertEqual(caught.exception.code, "CLONE_OWNERSHIP_CONFLICT")

    def test_dl47_clone_refuses_an_unpinned_or_latest_image(self):
        with self.assertRaises(br.BackupError) as bare:
            br.render_clone_compose({"mega2": "genedna/mega2"}, token="pin")
        self.assertEqual(bare.exception.code, "CLONE_IMAGE_NOT_FIXED")
        with self.assertRaises(br.BackupError) as latest:
            br.render_clone_compose({"mega2": "mega2:latest"}, token="pin")
        self.assertEqual(latest.exception.code, "CLONE_IMAGE_NOT_FIXED")
        text = br.render_clone_compose(CLONE_RUN_IMAGES, token="pin", data_root=Path("/tmp/clone-data"))
        self.assertIn(CLONE_IMAGES["mega2"], text)
        self.assertNotIn(":latest", text)

    def test_dl47_every_host_of_the_core_is_a_service_of_the_clone(self):
        images = {**CLONE_RUN_IMAGES, "megaui-next": "sha256:" + "5" * 64}
        text = br.render_clone_compose(images, token="hosts", data_root=Path("/tmp/clone-data"), database="project")
        blocks = dict(re.findall(r"^  ([a-z0-9-]+):\n((?:    .*\n)+)", text, re.M))
        services = [name for name in blocks if "image:" in blocks[name]]
        self.assertEqual(services, ["mega2", "postgres", "redis", "rustfs"])
        core = dict(re.findall(r'^      ([A-Z0-9_]+): "(.*)"$', blocks["mega2"], re.M))
        urls = {key: value for key, value in core.items() if "://" in value}
        self.assertEqual({key: urllib.parse.urlsplit(value).hostname for key, value in urls.items()}, {
            "MEGA_DATABASE__DB_URL": "postgres", "MEGA_REDIS__URL": "redis",
            "MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL": "rustfs",
        })
        self.assertEqual(urllib.parse.urlsplit(urls["MEGA_DATABASE__DB_URL"]).path, "/project")
        self.assertNotIn("ports:", text)
        local = {name: image for name, image in CLONE_RUN_IMAGES.items() if name != "rustfs"}
        self.assertIn('MEGA_OBJECT_STORAGE__STORAGE_TYPE: "local"', br.render_clone_compose(local, token="hosts"))
        for name in ("postgres", "redis"):
            partial = {key: image for key, image in CLONE_RUN_IMAGES.items() if key != name}
            with self.assertRaises(br.BackupError) as caught:
                br.render_clone_compose(partial, token="hosts")
            self.assertEqual(caught.exception.code, "CLONE_DEPENDENCY_MISSING")

    def test_dl47_core_starts_on_the_loaded_archive_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = clone_docker()
            inner, seen = docker.run, []

            def run(argv, **kwargs):
                if "up" in argv and argv[-1] == "mega2":
                    seen.append((dict(docker.clone.contents), docker.clone.buckets))
                return inner(argv, **kwargs)

            docker.run = run
            report = run_clone(tmp, docker=docker)
            self.assertEqual(seen, [({"mega2": CLONE_DUMP}, 1)])
            self.assertEqual(report["loaded_databases"], {"mega2": hashlib.sha256(CLONE_DUMP).hexdigest()})
            self.assertEqual((report["database_sessions"], report["rebind"]), (1, None))

    def test_dl47_clone_without_the_archive_or_a_core_session_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_promotable(tmp)
            docker = clone_docker()
            with self.assertRaises(br.BackupError) as missing:
                br.verify_clone(
                    docker, work_root=tmp, images=CLONE_RUN_IMAGES, promotable_root=Path(tmp) / "promotable",
                    plan=clone_plan(), transport=CloneTransport(), pg=CloneOutbox([]), token="t1",
                )
            self.assertEqual((missing.exception.code, docker.calls), ("CLONE_DATABASE_REQUIRED", []))
            docker.clone.sessions = 0
            with self.assertRaises(br.BackupError) as unused:
                run_clone(tmp, docker=docker)
            self.assertEqual(unused.exception.code, "CLONE_DATABASE_UNUSED")
            self.assertEqual(docker.running_services, set())

    def test_dl47_bound_copy_is_rebound_to_the_clone_server_before_the_core_starts(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = clone_docker()
            seen = []

            def rebind(runner, identity, target, **options):
                seen.append((target["network"], options["target_server_address"], options["target_server_port"],
                             options["image"], any(call[-1] == "mega2" and "up" in call for call in docker.calls)))
                return {"rebound": True}

            with mock.patch.object(br, "restore_identity_rebind", rebind):
                report = run_clone(tmp, docker=docker, identity=IDENTITY_DOC, runner=object())
            self.assertEqual(seen, [("mega2-verify-clone-t1", CloneServer.ADDRESS, 5432, CLONE_IMAGES["mega2"], False)])
            self.assertEqual(report["rebind"], {"rebound": True})

    def test_dl47_probes_reach_the_core_from_inside_the_clone(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = clone_docker()
            docker.clone.http = CloneTransport()
            report = run_clone(tmp, docker=docker, transport=br.CloneExecTransport())
            self.assertEqual([item["status"] for item in report["probes"]], ["pass"] * 4)
            sent = [call for call in docker.calls if "exec" in call and "curl" in call]
            self.assertTrue(sent)
            for call in sent:
                self.assertEqual(call[:3], ["compose", "-p", br.CLONE_PROJECT_PREFIX + "t1"])
                self.assertTrue(call[-1].startswith("http://127.0.0.1:9000/"))
            bound = br.CloneExecTransport().for_clone(docker, ["compose"], "http://127.0.0.1:19001")
            for method, url in (("GET", "http://127.0.0.1:9000/x"), ("POST", "http://127.0.0.1:19001/x")):
                with self.assertRaises(br.BackupError):
                    bound(method, url, {}, None)

    def test_dl47_cutover_failure_rebuilds_from_the_local_image_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = FakeDocker(
                containers={
                    "mega2": container_doc("mega2", image_id=CLONE_IMAGES["mega2"]),
                    "rustfs": container_doc("rustfs", image_id=CLONE_IMAGES["rustfs"]),
                },
                images=set(CLONE_IMAGES.values()),
            )
            fence = cutover_fence(
                docker, tmp, "tx-cut",
                [
                    container_doc("mega2", image_id=CLONE_IMAGES["mega2"]),
                    container_doc("rustfs", image_id=CLONE_IMAGES["rustfs"]),
                ],
                expected=["mega2", "rustfs", "megaui-next"],
            )
            report = br.cutover_failure_recovery(docker, FakePg(), tmp, fence, "tx-cut", maintenance_db="postgres")
            self.assertEqual(report["rebuilt"], ["mega2", "rustfs"])
            self.assertEqual(report["compose"], "rollback-compose-tx-cut.yml")
            self.assertEqual(report["images"], {
                "mega2": "mega2-rollback-restore/mega2/mega2:tx-cut",
                "rustfs": "mega2-rollback-restore/mega2/rustfs:tx-cut",
            })
            compose_text = (Path(tmp) / report["compose"]).read_text(encoding="utf-8")
            self.assertIn("mega2-rollback-restore/mega2/mega2:tx-cut", compose_text)
            self.assertNotIn("megaui-next", compose_text)
            compose_calls = [call for call in docker.calls if call[0] == "compose" and "up" in call]
            self.assertEqual(len(compose_calls), 2)
            for call in compose_calls:
                self.assertEqual(call[call.index("--pull") + 1], "never")
                self.assertIn("--force-recreate", call)

    def test_dl47_cutover_recovery_never_rewrites_the_shared_latest(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = FakeDocker(
                containers={"mega2": container_doc("mega2", image_id=CLONE_IMAGES["mega2"])},
                images={CLONE_IMAGES["mega2"]},
            )
            fence = cutover_fence(
                docker, tmp, "tx-pin",
                [container_doc("mega2", image_id=CLONE_IMAGES["mega2"])],
            )
            report = br.cutover_failure_recovery(
                docker, FakePg(), tmp, fence, "tx-pin", maintenance_db="postgres",
            )
            self.assertFalse(report["shared_latest_touched"])
            for name, image_id in report["images"].items():
                self.assertNotIn(":latest", image_id)
            for call in docker.calls:
                self.assertNotIn("latest", " ".join(call))
            with tempfile.TemporaryDirectory() as other:
                draft_docker = FakeDocker(
                    containers={"mega2": container_doc("mega2", image_id="mega2:latest")},
                    images={"mega2:latest"},
                )
                draft = br.restore_fence_document(
                    "tx-draft", [container_doc("mega2", image_id="mega2:latest")], CLONE_LOCK,
                )
                br.open_restore_fence_state(other, draft)
                Path(other, "rollback-compose-tx-draft.yml").write_text("services:\n", encoding="utf-8")
                with self.assertRaises(br.BackupError) as caught:
                    br.cutover_failure_recovery(draft_docker, FakePg(), other, draft, "tx-draft")
                self.assertEqual(caught.exception.code, "SHARED_LATEST_MUTATION")

    def test_dl47_cutover_recovery_returns_the_pg_preimage_in_reverse_apply_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            events = []
            docker = FakeDocker(
                containers={"mega2": container_doc("mega2", image_id=CLONE_IMAGES["mega2"])},
                images={CLONE_IMAGES["mega2"]},
                events=events,
            )
            fence = cutover_fence(
                docker, tmp, "tx-order",
                [container_doc("mega2", image_id=CLONE_IMAGES["mega2"])],
            )
            pg = FakePg(events=events)
            report = br.cutover_failure_recovery(
                docker, pg, tmp, fence, "tx-order", maintenance_db="postgres",
            )
            self.assertEqual(report["order"], ["mega2", "project"])
            self.assertEqual(pg.executed, [
                "REVOKE CONNECT ON DATABASE mega2 FROM PUBLIC",
                "GRANT CONNECT ON DATABASE project TO PUBLIC",
            ])
            self.assertLess(events.index(pg.executed[0]), events.index("UP mega2"))

    def test_dl47_cutover_recovery_never_touches_the_maintenance_acl(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = FakeDocker(
                containers={"mega2": container_doc("mega2", image_id=CLONE_IMAGES["mega2"])},
                images={CLONE_IMAGES["mega2"]},
            )
            fence = cutover_fence(
                docker, tmp, "tx-maint",
                [container_doc("mega2", image_id=CLONE_IMAGES["mega2"])],
            )
            pg = FakePg()
            report = br.cutover_failure_recovery(
                docker, pg, tmp, fence, "tx-maint", maintenance_db="postgres",
            )
            self.assertFalse(report["maintenance_acl_touched"])
            self.assertEqual(report["maintenance_untouched"], "postgres")
            for statement in pg.executed:
                self.assertNotIn("postgres", statement)
                self.assertFalse(br.statements_touch_database([statement], "postgres"), statement)

    def test_dl47_cutover_recovery_refuses_override_missing_preimage_and_tx_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = FakeDocker(
                containers={"mega2": container_doc("mega2", image_id=CLONE_IMAGES["mega2"])},
                images={CLONE_IMAGES["mega2"]},
            )
            fence = cutover_fence(
                docker, tmp, "tx-guard",
                [container_doc("mega2", image_id=CLONE_IMAGES["mega2"])],
            )
            with self.assertRaises(br.BackupError) as override:
                br.cutover_failure_recovery(
                    docker, FakePg(), tmp, fence, "tx-guard", maintenance_db="other",
                )
            self.assertEqual(override.exception.code, "EXTERNAL_PG_MAINTENANCE_MISMATCH")
            with self.assertRaises(br.BackupError) as mismatch:
                br.cutover_failure_recovery(docker, FakePg(), tmp, fence, "different")
            self.assertEqual(mismatch.exception.code, "RESTORE_FENCE_TX_MISMATCH")
            broken = json.loads(json.dumps(CLONE_LOCK))
            del broken["preimage"]["project"]
            with tempfile.TemporaryDirectory() as other:
                broken_docker = FakeDocker(
                    containers={"mega2": container_doc("mega2", image_id=CLONE_IMAGES["mega2"])},
                    images={CLONE_IMAGES["mega2"]},
                )
                broken_fence = cutover_fence(
                    broken_docker, other, "tx-miss",
                    [container_doc("mega2", image_id=CLONE_IMAGES["mega2"])],
                    lock=broken,
                )
                pg = FakePg()
                with self.assertRaises(br.BackupError) as missing:
                    br.cutover_failure_recovery(broken_docker, pg, other, broken_fence, "tx-miss")
                self.assertEqual(missing.exception.code, "EXTERNAL_PG_PREIMAGE_MISSING")
                self.assertEqual(pg.executed, [])

    def test_dl47_rebuild_failure_still_returns_the_pg_preimage(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = FakeDocker(
                containers={"mega2": container_doc("mega2", image_id=CLONE_IMAGES["mega2"])},
                images={CLONE_IMAGES["mega2"]},
                up_fails=True,
            )
            fence = cutover_fence(
                docker, tmp, "tx-up",
                [container_doc("mega2", image_id=CLONE_IMAGES["mega2"])],
            )
            pg = FakePg()
            with self.assertRaises(br.BackupError) as caught:
                br.cutover_failure_recovery(docker, pg, tmp, fence, "tx-up", maintenance_db="postgres")
            self.assertEqual(caught.exception.code, "ROLLBACK_REBUILD_FAILED")
            self.assertEqual(pg.executed, [
                "REVOKE CONNECT ON DATABASE mega2 FROM PUBLIC",
                "GRANT CONNECT ON DATABASE project TO PUBLIC",
            ])

    def test_dl47_missing_rollback_tag_is_repaired_from_the_recorded_image_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = FakeDocker(
                containers={"mega2": container_doc("mega2", image_id=CLONE_IMAGES["mega2"])},
                images={CLONE_IMAGES["mega2"]},
            )
            fence = br.restore_fence_document(
                "tx-repair",
                [container_doc("mega2", image_id=CLONE_IMAGES["mega2"])],
                CLONE_LOCK,
            )
            fence["rollback_tags"] = {
                "mega2": br.restore_rollback_tag("mega2", "mega2", "tx-repair"),
            }
            br.write_restore_rollback_compose(tmp, fence, "tx-repair")
            br.open_restore_fence_state(tmp, fence)
            report = br.cutover_failure_recovery(docker, FakePg(), tmp, fence, "tx-repair")
            self.assertEqual(docker.tags[report["images"]["mega2"]], CLONE_IMAGES["mega2"])
            self.assertEqual(report["compose"], "rollback-compose-tx-repair.yml")
            self.assertIn(["tag", CLONE_IMAGES["mega2"], report["images"]["mega2"]], docker.calls)

    def test_dl47_cutover_wrapper_recovers_after_a_failed_cutover(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = FakeDocker(
                containers={"mega2": container_doc("mega2", image_id=CLONE_IMAGES["mega2"])},
                images={CLONE_IMAGES["mega2"]},
            )
            fence = cutover_fence(
                docker, tmp, "tx-wrap",
                [container_doc("mega2", image_id=CLONE_IMAGES["mega2"])],
            )
            pg = FakePg()

            def boom():
                raise br.BackupError("CUTOVER_FAILED", "cutover stopped")

            with self.assertRaises(br.BackupError) as caught:
                br.run_cutover_with_recovery(boom, docker, pg, tmp, fence, "tx-wrap")
            self.assertEqual(caught.exception.code, "CUTOVER_FAILED")
            self.assertEqual(pg.executed, [
                "REVOKE CONNECT ON DATABASE mega2 FROM PUBLIC",
                "GRANT CONNECT ON DATABASE project TO PUBLIC",
            ])
            self.assertTrue(any(call[0] == "compose" and "up" in call for call in docker.calls))
            self.assertTrue(br.RESTORE_CLI_OPEN)

class Dl135Tests(unittest.TestCase):
    def test_dl135_missing_rollback_image_reports_rollback_image_missing(self):
        fence = br.restore_fence_document(
            "tx-missing",
            [
                container_doc("mega2", image_id=CLONE_IMAGES["mega2"]),
                container_doc("rustfs", image_id=CLONE_IMAGES["rustfs"]),
            ],
            CLONE_LOCK,
        )
        docker = FakeDocker(images={CLONE_IMAGES["mega2"]}, missing_images={CLONE_IMAGES["rustfs"]})
        with self.assertRaises(br.BackupError) as caught:
            br.cutover_image_precheck(docker, fence)
        self.assertEqual(caught.exception.code, "ROLLBACK_IMAGE_MISSING")
        self.assertIn("rustfs", caught.exception.message)
        self.assertEqual(br.cutover_image_precheck(
            FakeDocker(images=set(CLONE_IMAGES.values())), fence,
        )["missing"], 0)

    def test_dl135_present_images_pass_the_precheck(self):
        fence = br.restore_fence_document(
            "tx-ok", [container_doc("mega2", image_id=CLONE_IMAGES["mega2"])], CLONE_LOCK,
        )
        report = br.cutover_image_precheck(FakeDocker(images={CLONE_IMAGES["mega2"]}), fence)
        self.assertTrue(report["ok"])
        self.assertEqual(report["checked"], {"mega2": CLONE_IMAGES["mega2"]})
        self.assertEqual(report["missing"], 0)

    def test_dl135_cutover_recovery_refuses_when_the_local_image_is_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = FakeDocker(
                containers={"mega2": container_doc("mega2", image_id=CLONE_IMAGES["mega2"])},
                images=set(),
                missing_images={CLONE_IMAGES["mega2"]},
            )
            fence = br.restore_fence_document(
                "tx-gone", [container_doc("mega2", image_id=CLONE_IMAGES["mega2"])], CLONE_LOCK,
            )
            fence["rollback_tags"] = {"mega2": br.restore_rollback_tag("mega2", "mega2", "tx-gone")}
            br.write_restore_rollback_compose(tmp, fence, "tx-gone")
            br.open_restore_fence_state(tmp, fence)
            pg = FakePg()
            with self.assertRaises(br.BackupError) as caught:
                br.cutover_failure_recovery(docker, pg, tmp, fence, "tx-gone")
            self.assertEqual(caught.exception.code, "ROLLBACK_IMAGE_MISSING")
            self.assertFalse([call for call in docker.calls if call[0] == "compose"])
            self.assertEqual(pg.executed, [
                "REVOKE CONNECT ON DATABASE mega2 FROM PUBLIC",
                "GRANT CONNECT ON DATABASE project TO PUBLIC",
            ])

    def test_dl135_cutover_does_not_start_when_the_old_image_is_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = FakeDocker(
                containers={"mega2": container_doc("mega2", image_id=CLONE_IMAGES["mega2"])},
                images=set(),
                missing_images={CLONE_IMAGES["mega2"]},
            )
            fence = cutover_fence(
                docker, tmp, "tx-pre",
                [container_doc("mega2", image_id=CLONE_IMAGES["mega2"])],
            )
            started = []

            def action():
                started.append(True)
                return "cutover"

            with self.assertRaises(br.BackupError) as caught:
                br.run_cutover_with_recovery(action, docker, FakePg(), tmp, fence, "tx-pre")
            self.assertEqual(caught.exception.code, "ROLLBACK_IMAGE_MISSING")
            self.assertEqual(started, [])
            self.assertFalse([call for call in docker.calls if call[0] == "compose" and "up" in call])


class Dl135R3AdditionalTests(unittest.TestCase):
    def test_dl135_missing_image_returns_pg_and_skips_compose(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = clone_docker(missing_images=(CLONE_IMAGES["rustfs"],))
            fence = cutover_fence(docker, tmp, "tx-missing", [docker.containers["mega2"], docker.containers["rustfs"]])
            docker.missing_images.add(br.restore_rollback_tag("mega2", "rustfs", "tx-missing"))
            pg = FakePg()
            started = []
            with self.assertRaises(br.BackupError) as caught:
                br.run_cutover_with_recovery(lambda: started.append(True), docker, pg, tmp, fence, "tx-missing")
            self.assertEqual(caught.exception.code, "ROLLBACK_IMAGE_MISSING")
            self.assertEqual(started, [])
            self.assertTrue(pg.executed)
            self.assertFalse(any(call[0] == "compose" and "up" in call for call in docker.calls))

    def test_dl135_overlapping_absent_and_present_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = clone_docker()
            fence = cutover_fence(docker, tmp, "tx-overlap", [docker.containers["mega2"]])
            stored = json.loads(br.restore_fence_state_path(tmp).read_text(encoding="utf-8"))
            stored["absent_services"] = ["mega2"]
            br.restore_fence_state_path(tmp).write_text(json.dumps(stored), encoding="utf-8")
            started = []
            with self.assertRaises(br.BackupError) as caught:
                br.run_cutover_with_recovery(lambda: started.append(True), docker, FakePg(), tmp, fence, "tx-overlap")
            self.assertEqual(caught.exception.code, "RESTORE_FENCE_STATE_EMPTY")
            self.assertEqual(started, [])

    def test_dl135_mismatched_inspect_id_and_caller_fence_refuse(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = clone_docker()
            fence = cutover_fence(docker, tmp, "tx-mismatch", [docker.containers["mega2"]])
            recorded = fence["services"]["mega2"]["image_id"]
            original = docker.run

            def wrong_id(argv):
                if argv and argv[0] == "image" and argv[1] == "inspect" and argv[2] == recorded:
                    return 0, json.dumps([{"Id": "sha256:wrong"}]), ""
                return original(argv)

            docker.run = wrong_id
            with self.assertRaises(br.BackupError) as caught:
                br.cutover_image_precheck(docker, fence)
            self.assertEqual(caught.exception.code, "ROLLBACK_IMAGE_MISSING")
            docker.run = original
            other = dict(fence)
            other["external_pg_lock_state"] = dict(CLONE_LOCK)
            other["external_pg_lock_state"]["apply_order"] = ["mega2", "project", "postgres"]
            started = []
            with self.assertRaises(br.BackupError) as diverged:
                br.run_cutover_with_recovery(lambda: started.append(True), docker, FakePg(), tmp, other, "tx-mismatch")
            self.assertEqual(diverged.exception.code, "RESTORE_FENCE_STATE_SCHEMA")
            self.assertEqual(started, [])

    def test_dl135_floating_image_id_is_refused_before_the_action(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = clone_docker()
            fence = cutover_fence(docker, tmp, "tx-float", [docker.containers["mega2"]])
            stored = json.loads(br.restore_fence_state_path(tmp).read_text(encoding="utf-8"))
            stored["services"]["mega2"]["image_id"] = "mega2:latest"
            br.restore_fence_state_path(tmp).write_text(json.dumps(stored), encoding="utf-8")
            fence["services"]["mega2"]["image_id"] = "mega2:latest"
            started = []
            pg = FakePg()
            before = list(docker.calls)
            with self.assertRaises(br.BackupError) as caught:
                br.run_cutover_with_recovery(lambda: started.append(True), docker, pg, tmp, fence, "tx-float")
            self.assertEqual(caught.exception.code, "SHARED_LATEST_MUTATION")
            self.assertEqual(started, [])
            self.assertTrue(pg.executed)
            recovered = docker.calls[len(before):]
            self.assertFalse(any(call[0] == "compose" and "up" in call for call in recovered))
            self.assertFalse(any(call[0] == "tag" for call in recovered))

    def test_dl135_teardown_reread_failure_is_unchecked(self):
        def rows(n):
            if n == 3:
                raise RuntimeError("outbox read failed")
            return [outbox_row(1, "pending")]

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(br.BackupError) as caught:
                run_clone(tmp, pg=CloneOutbox(rows), token="ttear")
            self.assertEqual(caught.exception.code, "CLONE_OUTBOX_UNCHECKED")
            self.assertIsInstance(caught.exception.__cause__, RuntimeError)
            self.assertFalse((Path(tmp) / "verify-clone-ttear.yml").exists())

        def query_failed(n):
            if n == 3:
                raise br.BackupError("PG_QUERY_FAILED", "promotable outbox query failed")
            return [outbox_row(1, "pending")]

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(br.BackupError) as caught_query:
                run_clone(tmp, pg=CloneOutbox(query_failed), token="tquery")
            self.assertEqual(caught_query.exception.code, "CLONE_OUTBOX_UNCHECKED")
            self.assertIsInstance(caught_query.exception.__cause__, br.BackupError)
            self.assertEqual(caught_query.exception.__cause__.code, "PG_QUERY_FAILED")

    def test_dl135_uncertain_inspect_is_not_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = clone_docker()
            fence = cutover_fence(docker, tmp, "tx-uncertain", [docker.containers["mega2"]])
            original = docker.run

            def uncertain(argv):
                if argv and argv[0] == "image" and argv[1] == "inspect":
                    return 1, "", "daemon timeout"
                return original(argv)

            docker.run = uncertain
            with self.assertRaises(br.BackupError) as caught:
                br.cutover_image_precheck(docker, fence)
            self.assertEqual(caught.exception.code, "ROLLBACK_TAG_INSPECT_UNCERTAIN")


class Dl47R3AdditionalTests(unittest.TestCase):
    def test_dl47_clone_requires_the_core_service(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_promotable(tmp)
            with self.assertRaises(br.BackupError) as caught:
                br.verify_clone(clone_docker(), work_root=tmp, images={"rustfs": CLONE_IMAGES["rustfs"]}, promotable_root=Path(tmp) / "promotable", plan=clone_plan(), transport=CloneTransport(), pg=CloneOutbox([]), token="no-core")
            self.assertEqual(caught.exception.code, "CLONE_CORE_MISSING")

    def test_dl47_preexisting_clone_data_is_not_deleted(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_promotable(tmp)
            root = Path(tmp) / "verify-clone-data-t1"
            (root / "var-lib-mega2").mkdir(parents=True)
            sentinel = root / "keep"
            sentinel.write_bytes(b"keep")
            with self.assertRaises(br.BackupError) as caught:
                br.verify_clone(clone_docker(), work_root=tmp, images=CLONE_RUN_IMAGES, archive_path=clone_archive(tmp), promotable_root=Path(tmp) / "promotable", plan=clone_plan(), transport=CloneTransport(), pg=CloneOutbox([]), token="t1")
            self.assertEqual(caught.exception.code, "CLONE_DATA_RESIDUE")
            self.assertTrue(sentinel.is_file())

    def test_dl47_engine_scoped_conflict_does_not_touch_another_clone(self):
        with tempfile.TemporaryDirectory() as first_root, tempfile.TemporaryDirectory() as second_root:
            docker = clone_docker()
            br._claim_clone_owner(first_root, "t1", br.CLONE_PROJECT_PREFIX + "t1", "mega2-verify-clone-t1", docker=docker)
            try:
                with self.assertRaises(br.BackupError) as caught:
                    br.verify_clone(docker, work_root=second_root, images=CLONE_RUN_IMAGES, archive_path=clone_archive(second_root), promotable_root=Path(second_root) / "promotable", plan=clone_plan(), transport=CloneTransport(), pg=CloneOutbox([]), token="t1")
                self.assertEqual(caught.exception.code, "CLONE_OWNERSHIP_CONFLICT")
                self.assertTrue((Path(first_root) / br.CLONE_OWNER_NAME).is_file())
            finally:
                (Path(first_root) / br.CLONE_OWNER_NAME).unlink()
                with br._CLONE_ENGINE_GUARD:
                    br._CLONE_ENGINE_OWNERS.discard(br._clone_engine_key(docker, br.CLONE_PROJECT_PREFIX + "t1"))

    def test_dl47_maintenance_identity_is_required_before_pg_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = clone_docker()
            lock = dict(CLONE_LOCK)
            del lock["maintenance_db"]
            fence = cutover_fence(docker, tmp, "tx-maint", [docker.containers["mega2"]], lock=lock)
            pg = FakePg()
            with self.assertRaises(br.BackupError) as caught:
                br.cutover_failure_recovery(docker, pg, tmp, fence, "tx-maint", maintenance_db="postgres")
            self.assertEqual(caught.exception.code, "EXTERNAL_PG_MAINTENANCE_MISMATCH")
            self.assertEqual(pg.executed, [])

    def test_dl47_tag_failure_still_returns_the_pg_preimage(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = clone_docker()
            fence = cutover_fence(docker, tmp, "tx-tagfail", [docker.containers["mega2"]])
            docker.tags[br.restore_rollback_tag("mega2", "mega2", "tx-tagfail")] = CLONE_IMAGES["rustfs"]
            pg = FakePg()
            with self.assertRaises(br.BackupError):
                br.cutover_failure_recovery(docker, pg, tmp, fence, "tx-tagfail")
            self.assertTrue(pg.executed)
            self.assertTrue(any("GRANT" in statement or "REVOKE" in statement for statement in pg.executed))

    def test_dl47_cleanup_retry_does_not_conflict(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = clone_docker(down_fails=True)
            with self.assertRaises(br.BackupError):
                run_clone(tmp, docker=docker, token="retry")
            docker.down_fails = False
            report = run_clone(tmp, docker=docker, token="retry")
            self.assertTrue(report["temp_stack_removed"])

    def test_dl47_backup_archive_guard_is_retained(self):
        with self.assertRaises(ro.ProbeError):
            ro._case_backup_archive({}, None)


LEASE_CHILD = """
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from deploy_local.py import backup_restore as br
from tests import test_restore_clone_and_cutover as fixture
root = Path(sys.argv[2])
docker = fixture.clone_docker()
inner = docker.run
def run(argv, **kwargs):
    if argv[0] == "compose" and "up" in argv:
        (root / "up").write_text("x")
        while not (root / "release").exists():
            time.sleep(0.02)
    return inner(argv, **kwargs)
docker.run = run
fixture.run_clone(root, docker=docker, token=sys.argv[3])
print("verified")
"""


class CloneLeaseTests(unittest.TestCase):
    """DL-47/DL-89: one clone per work root across processes."""

    def start(self, tmp, token):
        child = subprocess.Popen(
            [sys.executable, "-B", "-c", LEASE_CHILD, str(Path(__file__).resolve().parents[1]), str(tmp), token],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.addCleanup(child.kill)
        deadline = time.monotonic() + 30
        while not (Path(tmp) / "up").exists() and child.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue((Path(tmp) / "up").exists())
        return child

    def test_dl47_live_clone_of_another_process_is_never_recovered(self):
        with tempfile.TemporaryDirectory() as tmp:
            child = self.start(tmp, "t1")
            data = Path(tmp) / "verify-clone-data-t1"
            before = sorted(str(path) for path in data.rglob("*"))
            # The same token would otherwise pass the ownership check.
            for token in ("t1", "t2"):
                docker = clone_docker()
                with self.assertRaises(br.BackupError) as caught:
                    run_clone(tmp, docker=docker, token=token)
                self.assertEqual(caught.exception.code, "CLONE_OWNERSHIP_CONFLICT")
                self.assertEqual(docker.calls, [])
            self.assertEqual(sorted(str(path) for path in data.rglob("*")), before)
            (Path(tmp) / "release").write_text("x", encoding="utf-8")
            out, err = child.communicate(timeout=30)
            self.assertEqual((child.returncode, out.strip()), (0, "verified"), err)
            self.assertFalse((Path(tmp) / br.CLONE_LEASE_NAME).exists())
            self.assertTrue(run_clone(tmp, token="t2")["temp_stack_removed"])

    def test_dl89_killed_clone_is_recovered_by_its_own_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            child = self.start(tmp, "t1")
            child.kill()
            child.communicate(timeout=30)
            self.assertTrue((Path(tmp) / br.CLONE_OWNER_NAME).is_file())
            docker = clone_docker()
            self.assertTrue(run_clone(tmp, docker=docker, token="t1")["ready"])
            verbs = [next(verb for verb in ("up", "down", "ps", "run") if verb in call)
                     for call in docker.calls if call[0] == "compose"]
            self.assertLess(verbs.index("down"), verbs.index("up"))
            self.assertFalse((Path(tmp) / br.CLONE_OWNER_NAME).exists())

    def test_dl47_slow_start_within_the_default_budget_is_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = clone_docker(ready_after=60)
            self.assertTrue(run_clone(tmp, docker=docker)["ready"])
            self.assertGreater(docker.ps_calls, 60)
