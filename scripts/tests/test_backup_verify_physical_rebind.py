"""DL-115/DL-132: DEP-DL-07 rebind, bound trial proof and opened backup verify CLI."""
import base64
import hashlib
import io
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import backup_restore as br
from tests import test_backup_verify as unbound_fixture
from tests.test_backup_verify import CORE_KEY, VAULT_STATE, vault_digest, vault_dump

ROOT = Path(__file__).resolve().parents[2]
HELP = (
    "usage: mega2 service rebind-storage-identity "
    "--database-url-fd FD --target-server-address HOST --target-server-port PORT "
    "--expected-identity-json JSON --mode rebind|verify-only"
)
IMAGE = "sha256:" + ("ab" * 32)
CORE_OID = 2200
SOURCE_OID = 16384
TARGET_OID = 19001
PROJECT_OID = 17001
TRIAL_DSN = "postgres://trial@127.0.0.1:5432/mega2"
LIVE_DSN = "postgres://backup:pw@live-source:5432/mega2"


def identity_document(oid=SOURCE_OID, binding=True, datname="mega2", extra=None):
    databases = {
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
    }
    if extra:
        databases.update(extra)
    aggregate = any(entry["has_mst2_physical_identity_binding"] for entry in databases.values())
    return {
        "schema": br.PG_IDENTITY_SCHEMA,
        "captured_at": "2026-12-17T00:00:00Z",
        "system_identifier": "7000000000000000001",
        "has_mst2_physical_identity_binding": aggregate,
        "databases": databases,
    }


def two_db_document():
    project = identity_document(oid=PROJECT_OID, binding=False, datname="project")["databases"]["project"]
    return identity_document(extra={"project": project})


def write_archive(path, document=None, marker=VAULT_STATE):
    document = document or identity_document()
    return br.write_archive(path, [
        {"name": "payload/data.txt", "data": "alpha", "mode": 0o600},
        {"name": br.VAULT_MARKER_MEMBER, "data": marker, "mode": 0o600},
        {"name": br.PG_IDENTITY_FILE, "data": json.dumps(document), "mode": 0o600},
    ] + dump_members(document))


CATALOG_NOTE = "-- catalog: "


def catalog_dump(entry, *, vault=True):
    """A plain dump that carries the archived binding row of one database."""
    return "%s%s\n%s" % (CATALOG_NOTE, json.dumps(entry), vault_dump() if vault else "CREATE TABLE t (a int);\n")


def dump_members(document):
    members = [{"name": "runtime/var-lib-mega2/vault/core_key.json", "data": CORE_KEY, "mode": 0o600}]
    for name, entry in sorted((document.get("databases") or {}).items()):
        members.append({
            "name": br.managed_export_name(name), "data": catalog_dump(entry, vault=name == "mega2"), "mode": 0o600,
        })
    return members


class FakeTrialServer:
    """An empty provisioned server; its catalogue exists only once a dump is loaded."""

    def __init__(self, docker, dsn):
        self.docker = docker
        self.dsn = dsn
        self.contents = {}
        self.dropped = []

    def exists(self, database):
        return database in self.contents

    def create(self, database):
        self.contents[database] = ""

    def drop(self, database):
        self.dropped.append(database)
        del self.contents[database]

    def load(self, database, dump, custom):
        text = Path(dump).read_text(encoding="utf-8")
        self.contents[database] += text
        entry = json.loads(text.splitlines()[0][len(CATALOG_NOTE):])
        self.docker.dsn_catalog.setdefault(self.dsn, {})[database] = self.docker._state_for(database, entry)

    def scalars(self, database, sql):
        text = self.contents[database]
        if sql == br.TRIAL_CONTENT_SQL:
            return [str(text.count("CREATE "))]
        if sql == br.VAULT_LOCATE_SQL:
            return ["public"] if "CREATE TABLE public.vault" in text else []
        if sql == br.VAULT_STATE_SQL % "public":
            return [vault_digest(text)]
        raise AssertionError("unexpected SQL %s" % sql)


def rewrite_index_extra(path, mutate):
    """Rewrite only `manifest.extra` (and refresh the sidecar anchor)."""
    with tarfile.open(path, "r:gz") as archive:
        entries = [(member, archive.extractfile(member).read()) for member in archive.getmembers()]
    os.chmod(path, 0o600)
    with tarfile.open(path, "w:gz") as archive:
        for member, data in entries:
            if member.name == "manifest.json":
                index = json.loads(data.decode("utf-8"))
                extra = dict(index.get("extra") or {})
                mutate(extra)
                index["extra"] = extra
                data = (json.dumps(index, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")
            info = tarfile.TarInfo(member.name)
            info.mode = member.mode
            info.mtime = 0
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    os.chmod(path, 0o600)
    refresh_sidecar(path)


def refresh_sidecar(path):
    index_sha = None
    with tarfile.open(path, "r:gz") as archive:
        for member in archive:
            if member.name == "manifest.json":
                index_sha = hashlib.sha256(archive.extractfile(member).read()).hexdigest()
    anchor = {
        "schema": br.ARCHIVE_ANCHOR_SCHEMA,
        "archive_sha256": hashlib.sha256(Path(path).read_bytes()).hexdigest(),
        "index_sha256": index_sha,
    }
    sidecar = br.archive_anchor_path(path)
    sidecar.write_text(json.dumps(anchor, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(sidecar, 0o600)


def strip_identity_extra(path):
    with tarfile.open(path, "r:gz") as archive:
        entries = [(member, archive.extractfile(member).read()) for member in archive.getmembers()]
    os.chmod(path, 0o600)
    with tarfile.open(path, "w:gz") as archive:
        for member, data in entries:
            if member.name == "manifest.json":
                index = json.loads(data.decode("utf-8"))
                extra = dict(index.get("extra") or {})
                for key in ("pg_identity_sha256", "pg_identity_databases", "pg_identity_oids", "pg_identity_binding"):
                    extra.pop(key, None)
                index["extra"] = extra
                data = (json.dumps(index, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")
            info = tarfile.TarInfo(member.name)
            info.mode = member.mode
            info.mtime = 0
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    os.chmod(path, 0o600)
    refresh_sidecar(path)


def forge_identity(path, mutate):
    with tarfile.open(path, "r:gz") as archive:
        entries = [(member, archive.extractfile(member).read()) for member in archive.getmembers()]
    rewritten = []
    new_identity = None
    for member, data in entries:
        if member.name == br.PG_IDENTITY_FILE:
            document = json.loads(data.decode("utf-8"))
            mutate(document)
            new_identity = (json.dumps(document, indent=2, sort_keys=True) + "\n").encode("utf-8")
            rewritten.append((member, new_identity))
        else:
            rewritten.append((member, data))
    os.chmod(path, 0o600)
    with tarfile.open(path, "w:gz") as archive:
        for member, data in rewritten:
            if member.name == "manifest.json":
                index = json.loads(data.decode("utf-8"))
                for item in index["members"]:
                    if item["name"] == br.PG_IDENTITY_FILE:
                        item["sha256"] = hashlib.sha256(new_identity).hexdigest()
                        item["size"] = len(new_identity)
                data = (json.dumps(index, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")
            info = tarfile.TarInfo(member.name)
            info.mode = member.mode
            info.mtime = 0
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    os.chmod(path, 0o600)
    refresh_sidecar(path)


def _labels(argv):
    labels = {}
    index = 0
    while index < len(argv):
        part = argv[index]
        if part == "--label" and index + 1 < len(argv):
            key, _, value = argv[index + 1].partition("=")
            labels[key] = value
            index += 2
            continue
        index += 1
    return labels


def _flag(argv, name, default=None):
    if name in argv:
        index = argv.index(name)
        if index + 1 < len(argv):
            return argv[index + 1]
    return default


def _shell_flag(command, name):
    match = re.search(r"%s\s+(\S+)" % re.escape(name), str(command or ""))
    if match is None:
        return None
    return shlex.split(match.group(1))[0]


def _functiondef(core_oid, database_oid):
    return (
        "CREATE OR REPLACE FUNCTION public.mst2_route_scope_valid(text)\n"
        " RETURNS boolean LANGUAGE sql IMMUTABLE\n"
        "AS $function$ SELECT $CORE_OID$::oid = %s::oid AND $DB_OID$ = %s $function$"
        % (core_oid, database_oid)
    )


class FakeDocker:
    """Isolated trial stack, DEP-DL-07 probe, fd-3 rebind and DSN-keyed catalogue."""

    def __init__(
        self,
        *,
        supported=True,
        rebind_rc=0,
        catalog_mode="ok",
        help_text=HELP,
        identity=None,
        live_status="running",
        text_rows=True,
        function_oid=None,
        function_names_database_oid=False,
        probe_timeout=False,
        probe_rm_fails=False,
        readbacks=None,
    ):
        self.supported = supported
        self.rebind_rc = rebind_rc
        self.catalog_mode = catalog_mode
        self.help_text = help_text
        self.identity = identity or identity_document()
        self.live_status = live_status
        self.text_rows = text_rows
        self.function_oid = CORE_OID if function_oid is None else function_oid
        self.function_names_database_oid = function_names_database_oid
        self.probe_timeout = probe_timeout
        self.probe_rm_fails = probe_rm_fails
        self.calls = []
        self.timeouts = []
        self.volumes = set()
        self.containers = set()
        self.removed = []
        self.vault = {}
        self.volume_info = {}
        self.volume_payload = {}
        self.container_info = {}
        self.container_ids = {}
        self.container_volume = {}
        self.dsn_by_container = {}
        self.dsn_catalog = {}
        self.copied = {}
        self.probe_containers = set()
        self.live_flip = False
        self._seq = 0
        self.networks = set()
        self.volume_files = {}
        self.projects = {}
        self.restarts = 0
        self.inputs = []
        self.health = None
        self.readbacks = list(readbacks or [])
        self.lose_writeback = False
        self.drop_rebind_field = False
        self.writeback_raw = None
        self.rebind_document = None
        self.up_rc = 0
        self.down_rc = 0
        self.restart_rc = 0
        self.unhealthy = False

    def _resolve_container(self, key):
        if key in self.container_ids:
            return self.container_ids[key]
        if key in self.containers:
            return key
        return None

    def _state_for(self, name, entry):
        bound = bool(entry.get("has_mst2_physical_identity_binding"))
        live_oid = TARGET_OID if name == "mega2" else int(entry.get("oid") or PROJECT_OID)
        return {
            "bound": bound,
            "live_oid": live_oid,
            "datname": name,
            "namespace": "mst2_metadata_namespace" if bound else None,
            "namespace_oid": CORE_OID if bound else None,
            "nspname": "public" if bound else None,
            "namespace_database_oid": entry.get("oid") if bound else None,
            "core_schema_oid": CORE_OID if bound else None,
            "functiondef": self._bound_functiondef(live_oid) if bound else None,
            "server_address": "source",
            "server_port": 5432,
        }

    def _bound_functiondef(self, live_oid):
        if self.function_names_database_oid:
            return (
                "CREATE OR REPLACE FUNCTION public.mst2_route_scope_valid(text)\n"
                " RETURNS boolean LANGUAGE sql IMMUTABLE\n"
                "AS $function$ SELECT $CORE_OID$::oid = %s::oid $function$" % live_oid
            )
        return _functiondef(self.function_oid, live_oid)

    def _container_document(self, name):
        meta = self.container_info.get(name) or {"id": name, "labels": {}}
        volume = self.container_volume.get(name)
        mounts = []
        if volume:
            mounts.append({"Type": "volume", "Name": volume, "Source": volume, "Destination": "/var/lib/mega2"})
        status = self.live_status
        if name == "mega2-core" and self.live_flip:
            status = "exited"
        state = {"Status": status, "Running": status == "running", "ExitCode": 0, "StartedAt": "2026-01-01T00:00:00Z"}
        if self.unhealthy:
            state["Health"] = {"Status": "unhealthy"}
        elif self.health is not None:
            state["Health"] = {"Status": self.health}
        return {
            "Id": meta["id"],
            "Name": "/" + name,
            "Image": IMAGE,
            "RestartCount": 0,
            "Config": {"Image": IMAGE, "Labels": dict(meta["labels"])},
            "HostConfig": {"RestartPolicy": {"Name": "no"}},
            "State": state,
            "Labels": dict(meta["labels"]),
            "Mounts": mounts,
        }

    def _oracle_text(self, state, database, sql):
        state = state or {}
        kind = br._oracle_sql_kind(sql)
        if kind == "regclass":
            return state.get("namespace") or ""
        if kind == "database":
            return "%s|%s" % (state.get("live_oid"), state.get("datname") or database)
        if kind == "namespace":
            if not state.get("namespace"):
                return ""
            return "%s|%s" % (state.get("namespace_oid"), state.get("nspname"))
        if kind == "functiondef":
            return state.get("functiondef") or ""
        if kind == "row":
            return "%s|%s|%s|public|%s|%s" % (
                state.get("namespace_database_oid"),
                state.get("datname") or database,
                state.get("core_schema_oid"),
                state.get("server_address"),
                state.get("server_port"),
            )
        return ""

    def oracle(self, dsn, database, sql):
        """Answer one frozen oracle query for the database behind `dsn`."""
        state = self.dsn_catalog.get(str(dsn)) or {}
        name = database or "mega2"
        entry = state.get(name) or {}
        kind = br._oracle_sql_kind(sql)
        if kind == "functiondef" and "to_regprocedure" not in str(sql) and not entry.get("bound"):
            # A real server errors on the regprocedure cast of an absent function.
            raise br.BackupError(
                "PG_IDENTITY_METADATA_MISMATCH",
                "function mst2_route_scope_valid(text) does not exist",
            )
        text = self._oracle_text(entry, name, sql)
        if kind == "functiondef":
            return [{"functiondef": text}]
        return [br._parse_oracle_text_row(sql, text)]

    def run(self, argv, timeout=None, input=None):
        argv = [str(part) for part in argv]
        self.calls.append(argv)
        self.timeouts.append(timeout)
        self.inputs.append(input)
        if argv[:2] == ["network", "inspect"]:
            name = argv[-1]
            if name not in self.networks:
                return (1, "", "Error: No such network: %s" % name)
            return (0, json.dumps([{"Name": name}]), "")
        if argv[0] == "compose":
            return self._compose(argv)
        if argv[:2] == ["volume", "inspect"]:
            name = argv[-1]
            if name not in self.volumes:
                return (1, "", "Error: No such volume: %s" % name)
            return (0, json.dumps([{"Name": name, "Labels": self.volume_info.get(name, {})}]), "")
        if argv[:2] == ["volume", "create"]:
            name = argv[-1]
            self.volumes.add(name)
            self.volume_info[name] = _labels(argv)
            return 0, name, ""
        if argv[:2] == ["volume", "rm"]:
            self.volumes.discard(argv[-1])
            self.volume_info.pop(argv[-1], None)
            self.volume_payload.pop(argv[-1], None)
            return 0, "", ""
        if argv[0] == "ps":
            names = sorted(self.containers)
            body = "\n".join(names)
            if body:
                body += "\n"
            return 0, body, ""
        if argv[0] == "inspect":
            name = self._resolve_container(argv[-1])
            if name is None:
                return (1, "", "Error: No such container: %s" % argv[-1])
            return (0, json.dumps([self._container_document(name)]), "")
        if argv[0] == "run" and "--help" in argv and "rebind-storage-identity" in argv:
            if "--network" not in argv or argv[argv.index("--network") + 1] != "none":
                return 1, "", "probe must be offline"
            if IMAGE not in argv:
                return 1, "", "probe must use the pinned image"
            name = _flag(argv, "--name")
            if not name or not name.startswith(br.REBIND_PROBE_PREFIX):
                return 1, "", "probe needs an owned container name"
            labels = _labels(argv)
            if br.TRIAL_RUN_LABEL not in labels:
                return 1, "", "probe needs the trial run label"
            self.probe_containers.add(name)
            self.containers.add(name)
            self.container_info[name] = {"id": "probe-" + name, "labels": labels}
            if self.probe_timeout:
                raise br.BackupError("BACKUP_DOCKER_TIMEOUT", "docker run timed out")
            self.containers.discard(name)
            self.probe_containers.discard(name)
            if not self.supported:
                return 1, "", "unknown command"
            return 0, self.help_text, ""
        if argv[0] == "run":
            name = argv[argv.index("--name") + 1] if "--name" in argv else "unnamed"
            labels = _labels(argv)
            mount = argv[argv.index("-v") + 1] if "-v" in argv else ""
            volume = mount.split(":", 1)[0] if mount else None
            self._seq += 1
            cid = "cid-%d" % self._seq
            self.containers.add(name)
            self.container_info[name] = {"id": cid, "labels": labels}
            self.container_ids[cid] = name
            if volume:
                self.container_volume[name] = volume
            return 0, cid, ""
        if argv[0] == "cp":
            url = Path(argv[1]).read_text(encoding="utf-8").strip()
            self.copied[argv[2]] = url
            container_id = argv[2].split(":", 1)[0]
            self.dsn_by_container[container_id] = url
            name = self._resolve_container(container_id)
            if name is not None:
                self.dsn_by_container[name] = url
            return 0, "", ""
        if argv[0] == "exec" and len(argv) > 2 and argv[1] == "-i":
            return self._bound_exec(argv, input)
        if argv[0] == "exec" and argv[2:3] == ["volume-write"]:
            return self._bound_exec(argv, input)
        if argv[0] == "exec" and argv[2:3] == ["volume-read"]:
            return self._bound_exec(argv, input)
        if argv[0] == "exec" and argv[2:4] == ["vault", "write"]:
            return self._bound_exec(argv, input)
        if argv[0] == "exec" and argv[2:4] == ["vault", "restore"]:
            name = self._resolve_container(argv[1])
            if name is None:
                return 1, "", "absent"
            volume = self.container_volume.get(name)
            self.volume_payload[volume] = argv[4]
            self.vault[name] = argv[4]
            return 0, "", ""
        if argv[0] == "exec" and argv[2:4] == ["vault", "read"]:
            name = self._resolve_container(argv[1])
            if name is None:
                return 1, "", "absent"
            volume = self.container_volume.get(name)
            value = self.volume_payload.get(volume)
            if value is None:
                return 1, "", "absent"
            return 0, value, ""
        if argv[0] == "exec" and "psql" in argv:
            return 1, "", "psql is not installed in the isolated trial image"
        if argv[0] == "exec" and "rebind-storage-identity" in " ".join(argv):
            joined = " ".join(argv)
            if "exec 3<" not in joined or "--database-url-fd 3" not in joined:
                return 1, "", "fd 3 was not opened"
            if self.rebind_rc != 0:
                return self.rebind_rc, "", "rebind failed"
            if self.catalog_mode == "malformed":
                return 0, "{not-json", ""
            container_id = argv[1]
            dsn = self.dsn_by_container.get(container_id) or self.dsn_by_container.get(self._resolve_container(container_id))
            if dsn is None:
                return 1, "", "rebind container has no installed trial URL"
            address = _shell_flag(joined, "--target-server-address")
            port = _shell_flag(joined, "--target-server-port")
            mode = "verify-only" if "verify-only" in joined else "rebind"
            target_dsn = dsn if self.catalog_mode != "divergent" else dsn + "?other=1"
            state = self.dsn_catalog.get(target_dsn) or {}
            if mode == "rebind" and self.catalog_mode in ("ok", "live-change", "divergent"):
                for entry in state.values():
                    if entry.get("bound"):
                        entry["namespace_database_oid"] = entry["live_oid"]
                        entry["server_address"] = address
                        entry["server_port"] = int(port) if str(port).isdigit() else port
            if self.catalog_mode == "stale":
                for entry in state.values():
                    if entry.get("bound"):
                        entry["functiondef"] = _functiondef(1, entry["live_oid"])
                        entry["core_schema_oid"] = 1
            self.live_flip = self.catalog_mode == "live-change"
            if mode == "verify-only" and self.readbacks:
                return 0, json.dumps(self.readbacks.pop(0)), ""
            if self.rebind_document is not None and mode == "rebind":
                return 0, json.dumps(self.rebind_document), ""
            return 0, json.dumps(self._typed_rebind(dsn, rebound=(mode == "rebind"))), ""
        if argv[0] == "rm":
            key = argv[-1]
            self.removed.append(key)
            if self.probe_rm_fails and key in self.probe_containers:
                return 1, "", "cannot remove probe container"
            name = self.container_ids.pop(key, None)
            if name is None and key in self.containers:
                name = key
            if name is not None:
                meta = self.container_info.pop(name, None)
                if meta:
                    self.container_ids.pop(meta.get("id"), None)
                self.containers.discard(name)
                self.probe_containers.discard(name)
                self.vault.pop(name, None)
            return 0, "", ""
        return 1, "", "unsupported command: %s" % argv[0]

    def _typed_rebind(self, dsn, *, rebound):
        state = self.dsn_catalog.get(str(dsn)) or {}
        databases = {}
        for name, entry in (self.identity.get("databases") or {}).items():
            row = state.get(name) or {}
            databases[name] = {
                "oid": row.get("live_oid") or entry.get("oid"),
                "system_identifier": self.identity.get("system_identifier"),
                "datname": entry.get("datname") or name,
                "has_mst2_physical_identity_binding": bool(entry.get("has_mst2_physical_identity_binding")),
            }
        primary = databases.get("mega2") or next(iter(databases.values()))
        return {
            "rebound": True if rebound else False,
            "oid": primary["oid"],
            "system_identifier": primary["system_identifier"],
            "datname": primary["datname"],
            "has_mst2_physical_identity_binding": primary["has_mst2_physical_identity_binding"],
            "databases": databases,
        }

    def _compose_names(self, path):
        text = Path(path).read_text(encoding="utf-8")
        container = volume = network = project = None
        labels = {}
        for line in text.splitlines():
            stripped = line.split("#", 1)[0].strip()
            if stripped.startswith("name:") and project is None:
                project = stripped.split(":", 1)[1].strip()
            if stripped.startswith("container_name:"):
                container = stripped.split(":", 1)[1].strip()
            if stripped.startswith("name:") and stripped.endswith("-data"):
                volume = stripped.split(":", 1)[1].strip()
            if stripped.startswith("name:") and stripped.endswith("-net"):
                network = stripped.split(":", 1)[1].strip()
            if stripped.startswith("%s:" % br.TRIAL_RUN_LABEL):
                labels[br.TRIAL_RUN_LABEL] = stripped.split(":", 1)[1].strip().strip("\"'")
        return project, container, volume, network, labels

    def _compose(self, argv):
        path = argv[argv.index("-f") + 1] if "-f" in argv else None
        project = argv[argv.index("-p") + 1] if "-p" in argv else None
        if "up" in argv:
            if "--pull" not in argv or argv[argv.index("--pull") + 1] != "never":
                return 1, "", "pull must be never"
            if path is None or not Path(path).is_file():
                return 1, "", "missing compose"
            _project, container, volume, network, labels = self._compose_names(path)
            if volume:
                self.volumes.add(volume)
                self.volume_info[volume] = dict(labels)
                self.volume_files.setdefault(volume, {})
            if self.up_rc != 0:
                return self.up_rc, "", "partial"
            self._seq += 1
            cid = "cid-%d" % self._seq
            self.containers.add(container)
            self.container_info[container] = {"id": cid, "labels": dict(labels)}
            self.container_ids[cid] = container
            self.container_volume[container] = volume
            self.projects[project] = {"container": container, "volume": volume, "network": network, "file": path}
            return 0, "", ""
        if "ps" in argv:
            info = self.projects.get(project) or {}
            container = info.get("container")
            if not container or container not in self.containers:
                return 1, "", "missing"
            return 0, (self.container_info[container]["id"] + "\n"), ""
        if "restart" in argv:
            self.restarts += 1
            info = self.projects.get(project) or {}
            volume = info.get("volume")
            if self.lose_writeback and volume:
                self.volume_files.get(volume, {}).pop("rebind-writeback.json", None)
            return self.restart_rc, "", "restart failed" if self.restart_rc else ""
        if "down" in argv:
            if self.down_rc != 0:
                return self.down_rc, "", "busy"
            info = self.projects.pop(project, None) or {}
            container = info.get("container")
            volume = info.get("volume")
            network = info.get("network")
            if container:
                meta = self.container_info.pop(container, None)
                if meta:
                    self.container_ids.pop(meta.get("id"), None)
                self.containers.discard(container)
                self.container_volume.pop(container, None)
                self.vault.pop(container, None)
            if volume:
                self.volumes.discard(volume)
                self.volume_info.pop(volume, None)
                self.volume_files.pop(volume, None)
            if network:
                self.networks.discard(network)
            return 0, "", ""
        return 1, "", "unsupported compose"

    def _stdin_text(self, payload):
        if payload is None:
            return ""
        if hasattr(payload, "read") and not isinstance(payload, (str, bytes, bytearray)):
            payload = payload.read()
        if isinstance(payload, (bytes, bytearray)):
            return bytes(payload).decode("ascii")
        return str(payload)

    def _bound_exec(self, argv, payload):
        cursor = 2 if len(argv) > 1 and argv[1] == "-i" else 1
        container = self._resolve_container(argv[cursor])
        if container is None:
            return 1, "", "absent"
        rest = argv[cursor + 1:]
        volume = self.container_volume.get(container)
        files = self.volume_files.setdefault(volume, {}) if volume else {}
        if rest[:2] == ["vault", "write"]:
            self.vault[container] = rest[2]
            self.volume_payload[volume] = rest[2]
            files["vault"] = rest[2]
            return 0, "", ""
        if rest[:1] == ["volume-write"]:
            files[rest[1]] = self._stdin_text(payload)
            return 0, "", ""
        if rest[:1] == ["volume-read"]:
            name = rest[1]
            if name == "rebind-writeback.json" and self.writeback_raw is not None:
                raw = self.writeback_raw.encode("utf-8") if isinstance(self.writeback_raw, str) else self.writeback_raw
                return 0, base64.b64encode(raw).decode("ascii"), ""
            if name not in files:
                return 1, "", "missing"
            raw = files[name]
            if name == "rebind-writeback.json" and self.drop_rebind_field:
                document = json.loads(base64.b64decode(raw.encode("ascii")).decode("utf-8"))
                document.pop("rebind", None)
                return 0, base64.b64encode(json.dumps(document).encode("utf-8")).decode("ascii"), ""
            return 0, raw, ""
        return 1, "", "unsupported bound exec"


class DsnCatalog:
    """SQL Catalog Oracle bound to one trial database URL; state lives in FakeDocker."""

    def __init__(self, docker, dsn):
        self.docker = docker
        self.database_url = dsn

    def query(self, sql, params=(), database=None):
        return self.docker.oracle(self.database_url, database, sql)


class MemoryCatalog:
    """Independent catalogue state. The verifier must not write this object."""

    def __init__(self, identity, *, core_oid=CORE_OID, target_oid=TARGET_OID, database_url=TRIAL_DSN):
        self.identity = identity
        self.core_oid = core_oid
        self.target_oid = target_oid
        self.database_url = database_url
        self.queries = []
        self.state = {}
        for name, entry in (identity.get("databases") or {}).items():
            bound = bool(entry.get("has_mst2_physical_identity_binding"))
            live_oid = target_oid if name == "mega2" else int(entry.get("oid") or PROJECT_OID)
            self.state[name] = {
                "bound": bound,
                "live_oid": live_oid,
                "namespace_database_oid": entry.get("oid") if bound else None,
                "namespace_oid": core_oid if bound else None,
                "core_schema_oid": core_oid if bound else None,
                "nspname": "public" if bound else None,
                "functiondef": _functiondef(core_oid, live_oid) if bound else None,
                "server_address": "source",
                "server_port": 5432,
            }

    def query(self, sql, params=(), database=None):
        self.queries.append((database, sql))
        name = database or "mega2"
        state = self.state.get(name) or {}
        kind = br._oracle_sql_kind(sql)
        if kind == "regclass":
            return [{"namespace": "mst2_metadata_namespace" if state.get("bound") else None}]
        if kind == "database":
            return [{"oid": state.get("live_oid"), "datname": name}]
        if kind == "namespace":
            return [{"oid": state.get("namespace_oid") if state.get("bound") else None,
                     "nspname": state.get("nspname") if state.get("bound") else None}]
        if kind == "functiondef":
            if "to_regprocedure" not in str(sql) and not state.get("bound"):
                raise br.BackupError("PG_IDENTITY_METADATA_MISMATCH",
                                     "function mst2_route_scope_valid(text) does not exist")
            return [{"functiondef": state.get("functiondef")}]
        if kind == "row":
            return [{
                "database_oid": state.get("namespace_database_oid"),
                "database_name": name,
                "core_schema_oid": state.get("core_schema_oid"),
                "core_schema": "public",
                "server_address": state.get("server_address"),
                "server_port": state.get("server_port"),
            }]
        raise br.BackupError("PG_IDENTITY_METADATA_MISMATCH", "unknown catalogue query")

    def apply_rebind(self, address="stub", port=5432):
        for state in self.state.values():
            if state.get("bound"):
                state["namespace_database_oid"] = state["live_oid"]
                state["server_address"] = address
                state["server_port"] = int(port)


def trial_options(path, tmp, docker, address="stub:5432", catalog=None, image=IMAGE, dsn=TRIAL_DSN,
                  **driver_extra):
    drivers = {
        "docker": docker,
        "work_root": str(Path(tmp) / "trial"),
        "trial_image": image,
        "trial_database_url": dsn,
        "trial_server": FakeTrialServer(docker, dsn),
    }
    drivers.update(driver_extra)
    if catalog is None and hasattr(docker, "oracle"):
        catalog = DsnCatalog(docker, dsn)
    if catalog is not None:
        drivers["catalog"] = catalog
    return {
        "archive": str(path),
        "trial_restore": True,
        "target_server_address": address,
        "drivers": drivers,
    }


class CatalogAbsenceTests(unittest.TestCase):
    """DL-115: the shipped oracle against a cursor that returns real row shapes."""

    ANSWERS = {
        "regclass": lambda bound: [{"to_regclass": "mst2_metadata_namespace" if bound else None}],
        "database": lambda bound: [{"oid": 19001, "datname": "mega2"}],
        "namespace": lambda bound: [{"oid": CORE_OID, "nspname": "public"}] if bound else [],
        "functiondef": lambda bound: [{"pg_get_functiondef": _functiondef(CORE_OID, 19001) if bound else None}],
        "row": lambda bound: [{
            "database_oid": SOURCE_OID, "database_name": "mega2", "core_schema_oid": CORE_OID,
            "core_schema": "public", "server_address": "source", "server_port": 5432,
        }],
    }

    def read(self, bound, **replaced):
        answers = dict(self.ANSWERS, **replaced)
        with mock.patch.object(br._DsnPg, "query", lambda _pg, sql, params=(): answers[br._oracle_sql_kind(sql)](bound)):
            return br.read_sql_catalog_oracle(br.TrialSqlCatalog(TRIAL_DSN), "mega2")

    def test_dl115_zero_rows_are_absence_for_an_unbound_database_only(self):
        observed = self.read(False)
        self.assertEqual((observed["namespace"], observed["nspname"], observed["functiondef"]), (None, None, None))
        self.assertTrue(br.compare_trial_archive_origin(identity_document(binding=False), observed))
        with self.assertRaises(br.BackupError) as caught:
            br.compare_trial_archive_origin(identity_document(), observed)
        self.assertEqual(caught.exception.code, "PG_IDENTITY_METADATA_MISMATCH")

    def test_dl115_bound_database_with_missing_metadata_is_still_refused(self):
        self.assertEqual(self.read(True)["namespace_database_oid"], SOURCE_OID)
        for kind in ("namespace", "row", "database"):
            with self.subTest(kind=kind), self.assertRaises(br.BackupError) as caught:
                self.read(True, **{kind: lambda bound: []})
            self.assertEqual(caught.exception.code, "PG_IDENTITY_METADATA_MISMATCH")


class LoadedArchiveProofTests(unittest.TestCase):
    """DL-132: the proof must come from the dumps of this archive."""

    def verify(self, tmp, members, prepare=None, document=None):
        path = Path(tmp) / "bound.tar.gz"
        br.write_archive(path, members)
        docker = FakeDocker(identity=document)
        options = trial_options(path, tmp, docker)
        if prepare is not None:
            prepare(options["drivers"]["trial_server"], docker)
        out, err = io.StringIO(), io.StringIO()
        code = br.verify_command(options, out=out, err=err)
        self.assertEqual((docker.containers, docker.volumes), (set(), set()))
        return json.loads(out.getvalue() if code == 0 else err.getvalue()), options["drivers"]["trial_server"], docker

    def members(self, document=None, marker=VAULT_STATE):
        document = document or identity_document()
        return [
            {"name": br.VAULT_MARKER_MEMBER, "data": marker, "mode": 0o600},
            {"name": br.PG_IDENTITY_FILE, "data": json.dumps(document), "mode": 0o600},
        ] + dump_members(document)

    def seed(self, server, docker):
        """A matching catalogue that did not come from the archive."""
        server.contents["mega2"] = catalog_dump(identity_document()["databases"]["mega2"])
        docker.dsn_catalog[server.dsn] = {
            "mega2": docker._state_for("mega2", identity_document()["databases"]["mega2"]),
        }

    def test_dl132_preseeded_catalog_without_dumps_proves_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            members = [item for item in self.members() if not item["name"].startswith("pg/")]
            payload, server, docker = self.verify(tmp, members, self.seed)
        self.assertEqual(payload["error"]["code"], "TRIAL_DATABASE_DUMP_MISSING")
        self.assertEqual(server.dropped, [])
        self.assertFalse(any("rebind-storage-identity" in " ".join(call) and "--help" not in call for call in docker.calls))

    def test_dl132_target_that_already_holds_objects_is_left_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            payload, server, _docker = self.verify(tmp, self.members(), self.seed)
        self.assertEqual(payload["error"]["code"], "TRIAL_TARGET_NOT_EMPTY")
        self.assertEqual(server.dropped, [])
        self.assertEqual(server.contents["mega2"], catalog_dump(identity_document()["databases"]["mega2"]))

    def test_dl132_provisioned_empty_database_is_loaded_and_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            payload, server, _docker = self.verify(tmp, self.members(), lambda server, _d: server.create("mega2"))
        self.assertTrue(payload["rollback_proven"])
        self.assertEqual(server.dropped, [])

    def test_dl115_failed_create_never_drops_the_other_owner(self):
        with tempfile.TemporaryDirectory() as tmp:
            members = self.members()
            names = sorted(name for name in identity_document()["databases"])

            def prepare(server, _docker):
                create = server.create

                def race(database):
                    create(database)
                    if database == names[-1]:
                        server.contents[database] = "other owner"
                        raise RuntimeError('database "%s" already exists' % database)

                server.create = race

            payload, server, _docker = self.verify(tmp, members, prepare)
        self.assertEqual(payload["error"]["code"], "TRIAL_DATABASE_LOAD_FAILED")
        self.assertIn(names[-1], payload["error"]["message"])
        self.assertEqual(server.contents, {names[-1]: "other owner"})
        self.assertEqual(server.dropped, names[:-1])

    def test_dl115_drop_is_bound_to_the_created_database(self):
        class Catalog:
            def __init__(self):
                self.oids, self.executed, self.next = {}, [], 50

            def query(self, _sql, params=()):
                return [{"oid": self.oids[params[0]]}] if params[0] in self.oids else []

            def execute(self, sql, _params=()):
                self.executed.append(sql)
                if sql.startswith("CREATE"):
                    self.next += 1
                    self.oids["mega2"] = self.next
                else:
                    self.oids.pop("mega2")

        catalog = Catalog()
        with mock.patch.object(br, "live_pg_from_url", return_value=catalog):
            server = br.TrialServerPg("postgresql://fixture.invalid/postgres")
        server.create("mega2")
        catalog.oids["mega2"] += 1
        with self.assertRaises(br.BackupError) as caught:
            server.drop("mega2")
        self.assertEqual(caught.exception.code, "TRIAL_CLEANUP_FAILED")
        self.assertEqual(len(catalog.executed), 1)
        catalog.oids["mega2"] -= 1
        server.drop("mega2")
        self.assertEqual(catalog.oids, {})

    def test_dl132_dump_without_the_archived_binding_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            members = self.members()
            entry = identity_document(binding=False)["databases"]["mega2"]
            for item in members:
                if item["name"] == "pg/mega2.export":
                    item["data"] = catalog_dump(entry)
            payload, server, _docker = self.verify(tmp, members)
        self.assertEqual(payload["error"]["code"], "PG_IDENTITY_METADATA_MISMATCH")
        self.assertEqual(server.dropped, ["mega2"])

    def test_dl132_missing_vault_rows_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            members = self.members()
            for item in members:
                if item["name"] == "pg/mega2.export":
                    item["data"] = catalog_dump(identity_document()["databases"]["mega2"], vault=False)
            payload, _server, _docker = self.verify(tmp, members)
        self.assertEqual(payload["error"]["code"], "VAULT_UNREADABLE")

    def test_dl115_mixed_bound_and_unbound_archive_is_proven(self):
        document = two_db_document()
        with tempfile.TemporaryDirectory() as tmp:
            payload, server, _docker = self.verify(tmp, self.members(document), document=document)
        self.assertTrue(payload["rollback_proven"], payload)
        self.assertEqual(sorted(payload["loaded_databases"]), ["mega2", "project"])
        self.assertEqual(server.dropped, ["project", "mega2"])


class IdentityRebindTests(unittest.TestCase):
    def test_dl115_trial_restore_refuses_a_target_without_the_dl07_primitive(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bound.tar.gz"
            write_archive(path)
            docker = FakeDocker(supported=False)
            err = io.StringIO()
            code = br.verify_command(trial_options(path, tmp, docker), out=io.StringIO(), err=err)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MEGA2_IDENTITY_REBIND_UNSUPPORTED")
            self.assertEqual(docker.volumes, set())
            self.assertEqual(docker.containers, set())

    def test_dl115_probe_uses_the_pinned_image_and_a_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bound.tar.gz"
            write_archive(path)
            docker = FakeDocker()
            code = br.verify_command(trial_options(path, tmp, docker), out=io.StringIO(), err=io.StringIO())
            self.assertEqual(code, 0)
            probes = [call for call in docker.calls if call and call[0] == "run" and "--help" in call]
            self.assertEqual(len(probes), 1)
            self.assertIn(IMAGE, probes[0])
            self.assertEqual(probes[0][probes[0].index("--network") + 1], "none")
            self.assertIn("--pull", probes[0])
            self.assertEqual(docker.timeouts[docker.calls.index(probes[0])], 15)
            probe_name = probes[0][probes[0].index("--name") + 1]
            self.assertTrue(probe_name.startswith(br.REBIND_PROBE_PREFIX))
            self.assertIn(br.TRIAL_RUN_LABEL, " ".join(probes[0]))
            starts = [call for call in docker.calls if call and call[0] == "compose" and "up" in call]
            self.assertTrue(starts)
            self.assertIn("--pull", starts[0])
            self.assertEqual(starts[0][starts[0].index("--pull") + 1], "never")
            self.assertTrue(starts[0][starts[0].index("-p") + 1].startswith("dltest-trial-"))
            self.assertEqual(docker.containers, set())
            self.assertEqual(docker.volumes, set())

    def test_dl115_probe_timeout_removes_the_owned_probe_container(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bound.tar.gz"
            write_archive(path)
            docker = FakeDocker(probe_timeout=True)
            err = io.StringIO()
            code = br.verify_command(trial_options(path, tmp, docker), out=io.StringIO(), err=err)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MEGA2_IDENTITY_REBIND_UNSUPPORTED")
            self.assertTrue(docker.removed)
            self.assertTrue(any(name.startswith(br.REBIND_PROBE_PREFIX) for name in docker.removed))
            self.assertEqual(docker.probe_containers, set())
            self.assertEqual(docker.containers, set())
            self.assertEqual(docker.volumes, set())
            self.assertFalse(any(call and call[0] == "cp" for call in docker.calls))
            self.assertFalse(any("rebind-storage-identity" in " ".join(call) and "--help" not in call
                                 for call in docker.calls))

    def test_dl115_probe_cleanup_failure_is_surfaced(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bound.tar.gz"
            write_archive(path)
            docker = FakeDocker(probe_timeout=True, probe_rm_fails=True)
            err = io.StringIO()
            code = br.verify_command(trial_options(path, tmp, docker), out=io.StringIO(), err=err)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "TRIAL_CLEANUP_FAILED")
            self.assertTrue(docker.probe_containers)

    def test_dl115_placeholder_image_is_refused_before_resources(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bound.tar.gz"
            write_archive(path)
            docker = FakeDocker()
            err = io.StringIO()
            code = br.verify_command(
                trial_options(path, tmp, docker, image="mega2-trial-image"),
                out=io.StringIO(),
                err=err,
            )
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MEGA2_IDENTITY_REBIND_UNSUPPORTED")
            self.assertEqual(docker.calls, [])

    def test_dl115_trial_target_must_be_independently_provisioned(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bound.tar.gz"
            write_archive(path)
            for overrides in ({"trial_database_url": None}, {"trial_database_url": ""}):
                docker = FakeDocker()
                options = trial_options(path, tmp, docker, **overrides)
                err = io.StringIO()
                code = br.verify_command(options, out=io.StringIO(), err=err)
                self.assertEqual(code, 2)
                self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MISSING_VALUE")
                self.assertEqual(docker.calls, [])
            shared = FakeDocker()
            options = trial_options(path, tmp, shared, dsn=LIVE_DSN, pg_dsn=LIVE_DSN)
            err = io.StringIO()
            code = br.verify_command(options, out=io.StringIO(), err=err)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "TRIAL_TARGET_NOT_ISOLATED")
            self.assertEqual(shared.calls, [])
            self.assertEqual(shared.copied, {})
            self.assertFalse(any("rebind-storage-identity" in " ".join(call) and "--help" not in call
                                 for call in shared.calls))
            live_shaped = FakeDocker()
            options = trial_options(path, tmp, live_shaped, dsn="postgres://trial@source:5432/mega2")
            err = io.StringIO()
            code = br.verify_command(options, out=io.StringIO(), err=err)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "TRIAL_TARGET_NOT_ISOLATED")
            self.assertEqual(live_shaped.copied, {})
            self.assertFalse(any("rebind-storage-identity" in " ".join(call) and "--help" not in call
                                 for call in live_shaped.calls))
            keyword = FakeDocker()
            options = trial_options(path, tmp, keyword, dsn="host=127.0.0.1 dbname=mega2")
            err = io.StringIO()
            code = br.verify_command(options, out=io.StringIO(), err=err)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "TRIAL_TARGET_NOT_ISOLATED")
            self.assertEqual(keyword.calls, [])

    def test_dl115_site_drivers_never_reuse_the_backup_dsn_for_the_trial(self):
        with mock_environ(MEGA_BACKUP_PG_DSN=LIVE_DSN):
            os.environ.pop("MEGA_BACKUP_TRIAL_DSN", None)
            bundle = br.site_drivers()
            self.assertIsNone(bundle["trial_database_url"])
            self.assertEqual(bundle["pg"].dsn, LIVE_DSN)
        with mock_environ(MEGA_BACKUP_PG_DSN=LIVE_DSN, MEGA_BACKUP_TRIAL_DSN=TRIAL_DSN):
            bundle = br.site_drivers()
            self.assertEqual(bundle["trial_database_url"], TRIAL_DSN)
            self.assertNotEqual(bundle["trial_database_url"], bundle["pg"].dsn)

    def test_dl115_rebind_runs_on_the_gc06_stub_and_on_the_sql_catalog_oracle(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bound.tar.gz"
            write_archive(path)
            docker = FakeDocker()
            out = io.StringIO()
            code = br.verify_command(trial_options(path, tmp, docker), out=out, err=io.StringIO())
            self.assertEqual(code, 0, out.getvalue())
            payload = json.loads(out.getvalue())
            self.assertTrue(payload["trial_restore"])
            self.assertTrue(payload["rollback_proven"])
            self.assertTrue(payload["live_untouched"])
            rebind_calls = [call for call in docker.calls if "rebind-storage-identity" in " ".join(call) and "--help" not in call]
            self.assertTrue(rebind_calls)
            self.assertTrue(any(call[0] == "exec" and call[1].startswith("cid-") for call in rebind_calls))
            self.assertTrue(any("exec 3<" in " ".join(call) for call in rebind_calls))
            self.assertEqual(docker.copied["cid-1:/tmp/dl115-trial.dsn"], TRIAL_DSN)
            # The oracle reads the same URL the container received on fd 3.
            self.assertFalse(any(call and call[0] == "exec" and "psql" in call for call in docker.calls))
            oracle = payload["catalog_oracle"]["mega2"]
            self.assertEqual(oracle["nspname"], "public")
            self.assertEqual(oracle["core_schema_oid"], CORE_OID)
            self.assertEqual(oracle["database_oid"], TARGET_OID)
            self.assertEqual(oracle["namespace_database_oid"], TARGET_OID)
            self.assertEqual(oracle["server_address"], "stub")
            self.assertEqual(oracle["server_port"], 5432)
            self.assertNotEqual(oracle["core_schema_oid"], oracle["database_oid"])
            self.assertEqual(docker.containers, set())
            self.assertEqual(docker.volumes, set())

    def test_dl115_non_default_target_address_and_port_are_enforced(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bound.tar.gz"
            write_archive(path)
            docker = FakeDocker()
            out = io.StringIO()
            code = br.verify_command(
                trial_options(path, tmp, docker, address="10.9.9.9:6543"), out=out, err=io.StringIO(),
            )
            self.assertEqual(code, 0, out.getvalue())
            oracle = json.loads(out.getvalue())["catalog_oracle"]["mega2"]
            self.assertEqual(oracle["server_address"], "10.9.9.9")
            self.assertEqual(oracle["server_port"], 6543)
            rebind = [call for call in docker.calls
                      if "rebind-storage-identity" in " ".join(call) and "--help" not in call][0]
            self.assertIn("--target-server-address 10.9.9.9", " ".join(rebind))
            self.assertIn("--target-server-port 6543", " ".join(rebind))

    def test_dl115_oracle_and_rebind_must_share_one_trial_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bound.tar.gz"
            write_archive(path)
            docker = FakeDocker(catalog_mode="divergent")
            err = io.StringIO()
            code = br.verify_command(trial_options(path, tmp, docker), out=io.StringIO(), err=err)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "PG_IDENTITY_METADATA_MISMATCH")
            self.assertIn("unchanged", err.getvalue())
            other = FakeDocker()
            err = io.StringIO()
            code = br.verify_command(
                trial_options(path, tmp, other, catalog=DsnCatalog(other, "postgres://trial@127.0.0.1:5432/other")),
                out=io.StringIO(), err=err,
            )
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "TRIAL_TARGET_NOT_ISOLATED")

    def test_dl115_rebind_evidence_requires_live_schema_oid_signature_and_endpoint(self):
        identity = identity_document()
        observed = br.read_sql_catalog_oracle(MemoryCatalog(identity), "mega2")
        with self.assertRaises(br.BackupError) as caught:
            br.compare_sql_catalog_oracle(identity, dict(observed, core_schema_oid=999),
                                          rebound=True, target_address="stub", target_port="5432")
        self.assertEqual(caught.exception.code, "PG_IDENTITY_METADATA_MISMATCH")
        with self.assertRaises(br.BackupError) as caught:
            br.compare_sql_catalog_oracle(identity, dict(observed, functiondef="CREATE FUNCTION mst2_route_scope_valid(integer) 2200"),
                                          rebound=True, target_address="stub", target_port="5432")
        self.assertEqual(caught.exception.code, "PG_IDENTITY_METADATA_MISMATCH")
        with self.assertRaises(br.BackupError) as caught:
            br.compare_sql_catalog_oracle(identity, dict(observed, functiondef=""),
                                          rebound=True, target_address="stub", target_port="5432")
        self.assertEqual(caught.exception.code, "PG_IDENTITY_METADATA_MISMATCH")
        with self.assertRaises(br.BackupError) as caught:
            br.compare_sql_catalog_oracle(identity, dict(observed, server_address=None, server_port=5432),
                                          rebound=True, target_address="stub", target_port="5432")
        self.assertEqual(caught.exception.code, "PG_IDENTITY_METADATA_MISMATCH")
        with self.assertRaises(br.BackupError) as caught:
            br.compare_sql_catalog_oracle(identity, dict(observed, server_address="stub", server_port=None),
                                          rebound=True, target_address="stub", target_port="5432")
        self.assertEqual(caught.exception.code, "PG_IDENTITY_METADATA_MISMATCH")
        with self.assertRaises(br.BackupError) as caught:
            br.compare_sql_catalog_oracle(identity, dict(observed, namespace_oid=None),
                                          rebound=True, target_address="stub", target_port="5432")
        self.assertEqual(caught.exception.code, "PG_IDENTITY_METADATA_MISMATCH")

    def test_dl115_two_database_archives_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "two.tar.gz"
            write_archive(path, two_db_document())
            out = io.StringIO()
            self.assertEqual(br.verify_command({"archive": str(path)}, out=out, err=io.StringIO()), 0)
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["classification"], "ARCHIVE_INTEGRITY_ONLY")
            docker = FakeDocker(identity=two_db_document())
            out2 = io.StringIO()
            code = br.verify_command(trial_options(path, tmp, docker), out=out2, err=io.StringIO())
            self.assertEqual(code, 0, out2.getvalue())
            oracle = json.loads(out2.getvalue())["catalog_oracle"]
            self.assertEqual(sorted(oracle), ["mega2", "project"])
            self.assertEqual(oracle["project"]["namespace"], None)
            self.assertEqual(oracle["project"]["functiondef"], "")
            self.assertEqual(oracle["mega2"]["nspname"], "public")
            self.assertIn("to_regprocedure", " ".join(oracle["mega2"]["queries"]))

    def test_dl115_sql_catalog_oracle_rejects_negative_noop_and_stale_controls(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bound.tar.gz"
            write_archive(path)
            for mode in ("noop", "stale"):
                docker = FakeDocker(catalog_mode=mode)
                err = io.StringIO()
                code = br.verify_command(trial_options(path, tmp, docker), out=io.StringIO(), err=err)
                self.assertEqual(code, 2, mode)
                self.assertEqual(json.loads(err.getvalue())["error"]["code"], "PG_IDENTITY_METADATA_MISMATCH", mode)
            matched = FakeDocker(catalog_mode="noop")
            err = io.StringIO()
            code = br.verify_command(trial_options(path, tmp, matched, address="source:5432"),
                                     out=io.StringIO(), err=err)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "PG_IDENTITY_METADATA_MISMATCH")
            self.assertIn("unchanged", err.getvalue())
            docker = FakeDocker(function_names_database_oid=True)
            err = io.StringIO()
            code = br.verify_command(trial_options(path, tmp, docker), out=io.StringIO(), err=err)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "PG_IDENTITY_METADATA_MISMATCH")

    def test_dl115_rebind_exit_codes_and_malformed_json_are_structured(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bound.tar.gz"
            write_archive(path)
            cases = (
                (22, "ok", "PG_IDENTITY_METADATA_MISMATCH"),
                (23, "ok", "REBIND_PRECONDITION_FAILED"),
                (0, "malformed", "IDENTITY_REBIND_FAILED"),
            )
            for rc, mode, expected in cases:
                docker = FakeDocker(rebind_rc=rc, catalog_mode=mode)
                err = io.StringIO()
                code = br.verify_command(trial_options(path, tmp, docker), out=io.StringIO(), err=err)
                self.assertEqual(code, 2, expected)
                self.assertEqual(json.loads(err.getvalue())["error"]["code"], expected)

    def test_dl115_verify_paths_forbid_direct_catalog_sql(self):
        with self.assertRaises(br.BackupError) as caught:
            br.assert_trial_command_safe(["exec", "cid-1", "psql", "-f", "/tmp/forge.sql"])
        self.assertEqual(caught.exception.code, "PG_IDENTITY_METADATA_MISMATCH")
        with self.assertRaises(br.BackupError) as caught_update:
            br.assert_trial_command_safe(["exec", "cid-1", "psql", "-c", "UPDATE mst2_metadata_namespace SET database_oid=1"])
        self.assertEqual(caught_update.exception.code, "PG_IDENTITY_METADATA_MISMATCH")
        with self.assertRaises(br.BackupError) as caught_restore:
            br.assert_trial_command_safe(["exec", "cid-1", "catalog-restore", "{}"])
        self.assertEqual(caught_restore.exception.code, "PG_IDENTITY_METADATA_MISMATCH")
        self.assertTrue(br.assert_trial_command_safe(["exec", "cid-1", "psql", "-At", "-c", br.SQL_CATALOG_ORACLE_QUERIES[0]]))

    def test_dl115_forged_physical_identity_refuses_with_metadata_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bound.tar.gz"
            write_archive(path)

            def bump(document):
                document["databases"]["mega2"]["oid"] = 99999
                document["databases"]["mega2"]["database_oid"] = 99999
                document["databases"]["mega2"]["namespace_database_oid"] = 99999

            forge_identity(path, bump)
            err = io.StringIO()
            code = br.verify_command({"archive": str(path)}, out=io.StringIO(), err=err)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "PG_IDENTITY_METADATA_MISMATCH")

            path2 = Path(tmp) / "stripped.tar.gz"
            write_archive(path2)
            strip_identity_extra(path2)
            out = io.StringIO()
            self.assertEqual(br.verify_command({"archive": str(path2)}, out=out, err=io.StringIO()), 0)
            self.assertEqual(json.loads(out.getvalue())["classification"], "ARCHIVE_INTEGRITY_LEGACY")
            docker = FakeDocker()
            err = io.StringIO()
            code = br.verify_command(trial_options(path2, tmp, docker), out=io.StringIO(), err=err)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "ARCHIVE_INTEGRITY_LEGACY")
            self.assertEqual(docker.calls, [])

    def test_dl115_forged_binding_flag_and_partial_oid_map_are_normalized(self):
        with tempfile.TemporaryDirectory() as tmp:
            flagged = Path(tmp) / "flagged.tar.gz"
            write_archive(flagged)

            def drop_aggregate(document):
                document["has_mst2_physical_identity_binding"] = False

            forge_identity(flagged, drop_aggregate)
            err = io.StringIO()
            code = br.verify_command({"archive": str(flagged)}, out=io.StringIO(), err=err)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "PG_IDENTITY_METADATA_MISMATCH")

            namespace = Path(tmp) / "namespace.tar.gz"
            write_archive(namespace)

            def move_namespace_oid(document):
                document["databases"]["mega2"]["namespace_database_oid"] = 12345

            forge_identity(namespace, move_namespace_oid)
            err = io.StringIO()
            code = br.verify_command({"archive": str(namespace)}, out=io.StringIO(), err=err)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "PG_IDENTITY_METADATA_MISMATCH")

            partial = Path(tmp) / "partial.tar.gz"
            write_archive(partial, two_db_document())
            rewrite_index_extra(partial, lambda extra: extra.update({"pg_identity_oids": {"mega2": SOURCE_OID}}))
            out = io.StringIO()
            self.assertEqual(br.verify_command({"archive": str(partial)}, out=out, err=io.StringIO()), 0)
            self.assertEqual(json.loads(out.getvalue())["classification"], "ARCHIVE_INTEGRITY_LEGACY")
            docker = FakeDocker(identity=two_db_document())
            err = io.StringIO()
            code = br.verify_command(trial_options(partial, tmp, docker), out=io.StringIO(), err=err)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "ARCHIVE_INTEGRITY_LEGACY")
            self.assertEqual(docker.calls, [])

            for mutate in (
                lambda extra: extra.update({"pg_identity_oids": ["mega2", "project"]}),
                lambda extra: extra.update({"pg_identity_oids": "mega2"}),
                lambda extra: extra.update({"pg_identity_oids": {"mega2": SOURCE_OID, "project": PROJECT_OID, "ghost": 1}}),
                lambda extra: extra.update({"pg_identity_oids": {"mega2": "16384", "project": PROJECT_OID}}),
            ):
                wrong = Path(tmp) / ("wrong-%d.tar.gz" % abs(hash(str(mutate))) )
                write_archive(wrong, two_db_document())
                rewrite_index_extra(wrong, mutate)
                err = io.StringIO()
                code = br.verify_command({"archive": str(wrong)}, out=io.StringIO(), err=err)
                self.assertEqual(code, 2)
                self.assertEqual(json.loads(err.getvalue())["error"]["code"], "PG_IDENTITY_METADATA_MISMATCH")

    def test_dl115_missing_archive_and_omitted_archive_refuse(self):
        err = io.StringIO()
        self.assertEqual(br.verify_command({"archive": "/nonexistent.tar.gz"}, out=io.StringIO(), err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "BACKUP_ARCHIVE_MISSING")
        err = io.StringIO()
        self.assertEqual(br.cli(["verify"], err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "BACKUP_ARCHIVE_MISSING")

    def test_dl115_open_verify_entry_classifies_bound_and_unbound_archives(self):
        self.assertIs(br.BACKUP_VERIFY_CLI_OPEN, True)
        self.assertIsNone(br.gate_refusal_code("backup verify"))
        with tempfile.TemporaryDirectory() as tmp:
            bound = Path(tmp) / "bound.tar.gz"
            unbound = Path(tmp) / "unbound.tar.gz"
            write_archive(bound, identity_document(binding=True))
            write_archive(unbound, identity_document(binding=False))
            out = io.StringIO()
            self.assertEqual(br.cli(["verify", str(bound)], out=out, err=io.StringIO()), 0)
            self.assertEqual(json.loads(out.getvalue())["classification"], "ARCHIVE_INTEGRITY_ONLY")
            out = io.StringIO()
            self.assertEqual(br.cli(["verify", str(unbound)], out=out, err=io.StringIO()), 0)
            self.assertEqual(json.loads(out.getvalue())["classification"], "ARCHIVE_INTEGRITY")

    def test_dl115_dry_run_trial_restore_is_refused_before_resources(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bound.tar.gz"
            write_archive(path)
            docker = FakeDocker()
            options = trial_options(path, tmp, docker)
            options["dry_run"] = True
            err = io.StringIO()
            code = br.verify_command(options, out=io.StringIO(), err=err)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "TRIAL_DRY_RUN_FORBIDDEN")
            self.assertEqual(docker.calls, [])

    def test_dl115_unknown_identity_trial_is_refused_before_resources(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "unknown.tar.gz"
            br.write_archive(path, [
                {"name": "payload/data.txt", "data": "alpha", "mode": 0o600},
                {"name": br.VAULT_MARKER_MEMBER, "data": VAULT_STATE, "mode": 0o600},
            ])
            docker = FakeDocker()
            err = io.StringIO()
            code = br.verify_command(trial_options(path, tmp, docker), out=io.StringIO(), err=err)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "TRIAL_IDENTITY_UNKNOWN")
            self.assertEqual(docker.calls, [])

    def test_dl115_unbound_trial_restore_and_rebind_failure_clean_owned_roots(self):
        with tempfile.TemporaryDirectory() as tmp:
            unbound = Path(tmp) / "unbound.tar.gz"
            write_archive(unbound, identity_document(binding=False))
            docker = unbound_fixture.FakeDocker()
            out, err = io.StringIO(), io.StringIO()
            options = trial_options(unbound, tmp, docker)
            options["drivers"]["images"] = {"postgres": unbound_fixture.PG_IMAGE, "mega2": IMAGE}
            code = br.verify_command(options, out=out, err=err)
            self.assertEqual(code, 0, err.getvalue())
            self.assertEqual(json.loads(out.getvalue())["trial_databases"], ["mega2"])
            self.assertEqual(docker.containers, set())
            self.assertEqual(docker.volumes, set())
            bound = Path(tmp) / "bound.tar.gz"
            write_archive(bound)
            failing = FakeDocker(rebind_rc=1)
            err = io.StringIO()
            code = br.verify_command(trial_options(bound, tmp, failing), out=io.StringIO(), err=err)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "IDENTITY_REBIND_FAILED")
            self.assertEqual(failing.containers, set())
            self.assertEqual(failing.volumes, set())

    def test_dl115_live_environment_change_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bound.tar.gz"
            write_archive(path)
            docker = FakeDocker(catalog_mode="live-change")
            docker.containers.add("mega2-core")
            docker.container_info["mega2-core"] = {"id": "live-id", "labels": {"role": "live"}}
            docker.container_ids["live-id"] = "mega2-core"
            err = io.StringIO()
            code = br.verify_command(trial_options(path, tmp, docker), out=io.StringIO(), err=err)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "TRIAL_LIVE_CHANGED")
            self.assertTrue(any(call and call[0] == "inspect" for call in docker.calls))

    def test_dl115_help_requires_five_frozen_flags(self):
        self.assertEqual(
            list(br.REBIND_REQUIRED_FLAGS),
            [
                "--database-url-fd",
                "--target-server-address",
                "--target-server-port",
                "--expected-identity-json",
                "--mode",
            ],
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bound.tar.gz"
            write_archive(path)
            docker = FakeDocker(help_text="usage: mega2 service rebind-storage-identity --database-url-fd FD")
            err = io.StringIO()
            code = br.verify_command(trial_options(path, tmp, docker), out=io.StringIO(), err=err)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MEGA2_IDENTITY_REBIND_UNSUPPORTED")

    def test_dl115_cli_subprocess_refuses_unsupported_trial_and_missing_archive(self):
        script = ROOT / "deploy-local.sh"
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        proc = subprocess.run(
            [str(script), "--non-interactive", "backup", "verify", "/nonexistent.tar.gz"],
            check=False, capture_output=True, text=True, env=env,
        )
        blob = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 2)
        self.assertIn("BACKUP_ARCHIVE_MISSING", blob)
        self.assertNotIn("BACKUP_VERIFY_NOT_YET_ENABLED", blob)
        from deploy_local.py import app
        self.assertIn(115, app.DELIVERED_CLOSURES)
        self.assertIsNone(app.evaluate_gate(["backup", "verify", "/nonexistent.tar.gz"]))
        self.assertIn("--target-server-port", Path(br.__file__).read_text(encoding="utf-8"))
        self.assertNotIn("prove_rollback", Path(br.__file__).read_text(encoding="utf-8"))


PINNED = {"mega2": IMAGE}


def write_bound(path, document=None, marker=VAULT_STATE, payload="alpha"):
    document = document or identity_document()
    members = [
        {"name": br.VAULT_MARKER_MEMBER, "data": marker, "mode": 0o600},
        {"name": br.PG_IDENTITY_FILE, "data": json.dumps(document), "mode": 0o600},
    ]
    if payload is not None:
        members.insert(0, {"name": "payload/data.txt", "data": payload, "mode": 0o600})
    if marker is None:
        members = [item for item in members if item["name"] != br.VAULT_MARKER_MEMBER]
    return br.write_archive(path, members + dump_members(document))


def typed_readback(oid=TARGET_OID, document=None, **overrides):
    document = document or identity_document()
    databases = {}
    for name, entry in (document.get("databases") or {}).items():
        live = oid if name == "mega2" else int(entry.get("oid") or PROJECT_OID)
        databases[name] = {
            "oid": live,
            "system_identifier": document.get("system_identifier"),
            "datname": entry.get("datname") or name,
            "has_mst2_physical_identity_binding": bool(entry.get("has_mst2_physical_identity_binding")),
        }
    primary = databases.get("mega2") or next(iter(databases.values()))
    payload = {
        "rebound": True,
        "oid": primary["oid"],
        "system_identifier": primary["system_identifier"],
        "datname": primary["datname"],
        "has_mst2_physical_identity_binding": primary["has_mst2_physical_identity_binding"],
        "databases": databases,
    }
    payload.update(overrides)
    if "databases" not in overrides and "oid" in overrides:
        payload["databases"]["mega2"]["oid"] = overrides["oid"]
        payload["oid"] = overrides["oid"]
    return payload


def _exec_command(call):
    if not call or call[0] != "exec":
        return []
    cursor = 2 if len(call) > 1 and call[1] == "-i" else 1
    return call[cursor + 1:]


def _b64(value):
    raw = value.encode("utf-8") if isinstance(value, str) else bytes(value)
    return base64.b64encode(raw).decode("ascii")


class BoundTrialProofTests(unittest.TestCase):
    def test_dl132_gc06_stub_proves_rollback_after_two_matching_starts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bound.tar.gz"
            write_bound(path)
            docker = FakeDocker()
            out = io.StringIO()
            err = io.StringIO()
            options = trial_options(path, tmp, docker)
            code = br.verify_command(options, out=out, err=err)
            self.assertEqual(code, 0, err.getvalue())
            payload = json.loads(out.getvalue())
            self.assertEqual(sorted(payload["loaded_databases"]), ["mega2"])
            self.assertEqual(options["drivers"]["trial_server"].dropped, ["mega2"])
            self.assertTrue(payload["rollback_proven"])
            self.assertTrue(payload["persisted"])
            self.assertEqual(payload["first_readback"]["oid"], TARGET_OID)
            self.assertEqual(payload["second_readback"]["oid"], TARGET_OID)
            self.assertEqual(payload["vault_value"], VAULT_STATE)
            vault_writes = [call for call in docker.calls if _exec_command(call)[:2] == ["vault", "write"]]
            rebinds = [call for call in docker.calls if call[:1] == ["exec"] and "rebind-storage-identity" in " ".join(call)]
            self.assertTrue(vault_writes)
            self.assertLess(docker.calls.index(vault_writes[0]), docker.calls.index(rebinds[0]))
            up = [call for call in docker.calls if call[:1] == ["compose"] and "up" in call][0]
            self.assertEqual(up[up.index("--pull") + 1], "never")
            self.assertEqual(docker.restarts, 2)
            self.assertTrue(any("exec 3<" in " ".join(call) for call in rebinds))
            self.assertEqual(docker.copied["cid-1:/tmp/dl115-trial.dsn"], TRIAL_DSN)
            self.assertFalse(any(call and call[0] == "exec" and "psql" in call for call in docker.calls))
            self.assertEqual(docker.containers, set())
            self.assertEqual(docker.volumes, set())

    def test_dl132_oid_perturbation_and_second_start_drift_are_not_proven(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bound.tar.gz"
            write_bound(path)
            docker = FakeDocker(readbacks=[typed_readback(TARGET_OID), typed_readback(99999)])
            err = io.StringIO()
            out = io.StringIO()
            code = br.verify_command(trial_options(path, tmp, docker), out=out, err=err)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "IDENTITY_READBACK_DRIFT")
            self.assertNotIn('"rollback_proven": true', out.getvalue())
            self.assertEqual(docker.containers, set())
            self.assertEqual(docker.volumes, set())

    def test_dl132_missing_writeback_and_lost_vault_are_not_proven(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing-vault.tar.gz"
            write_bound(missing, marker=None)
            err = io.StringIO()
            self.assertEqual(br.verify_command(trial_options(missing, tmp, FakeDocker()), out=io.StringIO(), err=err), 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "VAULT_VALUE_ABSENT")
            path = Path(tmp) / "bound.tar.gz"
            write_bound(path)
            lost = FakeDocker()
            lost.lose_writeback = True
            err3 = io.StringIO()
            self.assertEqual(br.verify_command(trial_options(path, tmp, lost), out=io.StringIO(), err=err3), 2)
            self.assertEqual(json.loads(err3.getvalue())["error"]["code"], "IDENTITY_WRITEBACK_MISSING")

    def test_dl132_parsed_writeback_mismatch_and_unbound_first_readback_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bound.tar.gz"
            write_bound(path)
            forged = FakeDocker()
            view = typed_readback()
            forged.writeback_raw = json.dumps({
                "identity": view,
                "rebind": typed_readback(55555),
            })
            err = io.StringIO()
            self.assertEqual(br.verify_command(trial_options(path, tmp, forged), out=io.StringIO(), err=err), 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "IDENTITY_WRITEBACK_MISSING")

            two = Path(tmp) / "two.tar.gz"
            write_bound(two, two_db_document())
            drifted = FakeDocker(identity=two_db_document())
            original = drifted.run

            def drift_unbound(argv, timeout=None, input=None):
                result = original(argv, timeout=timeout, input=input)
                if argv and argv[0] == "compose" and "restart" in argv and drifted.restarts == 1:
                    for state in drifted.dsn_catalog.values():
                        if "project" in state:
                            state["project"]["live_oid"] = 1
                return result

            drifted.run = drift_unbound
            err2 = io.StringIO()
            code = br.verify_command(trial_options(two, tmp, drifted), out=io.StringIO(), err=err2)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err2.getvalue())["error"]["code"], "IDENTITY_READBACK_DRIFT")

    def test_dl132_noop_rebind_cannot_prove_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bound.tar.gz"
            write_bound(path)
            docker = FakeDocker(catalog_mode="noop")
            err = io.StringIO()
            code = br.verify_command(trial_options(path, tmp, docker), out=io.StringIO(), err=err)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "PG_IDENTITY_METADATA_MISMATCH")

    def test_dl132_every_archive_database_is_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "two.tar.gz"
            write_bound(path, two_db_document())
            docker = FakeDocker(identity=two_db_document())
            out = io.StringIO()
            code = br.verify_command(trial_options(path, tmp, docker), out=out, err=io.StringIO())
            self.assertEqual(code, 0, out.getvalue())
            payload = json.loads(out.getvalue())
            self.assertTrue(payload["rollback_proven"])
            self.assertEqual(sorted(payload["first_readback"]["databases"]), ["mega2", "project"])
            self.assertEqual(sorted(payload["catalog_oracle"]), ["mega2", "project"])
            missing = typed_readback(document=two_db_document())
            missing["databases"] = {"mega2": missing["databases"]["mega2"]}
            docker_missing = FakeDocker(identity=two_db_document(), readbacks=[missing, missing])
            err = io.StringIO()
            self.assertEqual(br.verify_command(trial_options(path, tmp, docker_missing), out=io.StringIO(), err=err), 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "IDENTITY_READBACK_FAILED")

    def test_dl132_unknown_and_legacy_identity_fail_closed_before_resources(self):
        with tempfile.TemporaryDirectory() as tmp:
            unknown = Path(tmp) / "unknown.tar.gz"
            br.write_archive(unknown, [
                {"name": "payload/data.txt", "data": "alpha", "mode": 0o600},
                {"name": br.VAULT_MARKER_MEMBER, "data": VAULT_STATE, "mode": 0o600},
            ])
            docker = FakeDocker()
            err = io.StringIO()
            self.assertEqual(br.verify_command(trial_options(unknown, tmp, docker), out=io.StringIO(), err=err), 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "TRIAL_IDENTITY_UNKNOWN")
            self.assertEqual(docker.calls, [])
            legacy = Path(tmp) / "legacy.tar.gz"
            write_bound(legacy)
            strip_identity_extra(legacy)
            docker2 = FakeDocker()
            err2 = io.StringIO()
            self.assertEqual(br.verify_command(trial_options(legacy, tmp, docker2), out=io.StringIO(), err=err2), 2)
            self.assertEqual(json.loads(err2.getvalue())["error"]["code"], "ARCHIVE_INTEGRITY_LEGACY")
            self.assertEqual(docker2.calls, [])

    def test_dl132_image_pins_and_compose_pull_never(self):
        with tempfile.TemporaryDirectory() as tmp:
            compose = Path(tmp) / "trial-compose.yml"
            project = "dltest-trial-abc"
            container = project + "-mega2"
            text = br.render_trial_compose(
                PINNED, project=project, volume=project + "-data", network=project + "-net", container=container
            )
            compose.write_text(text, encoding="utf-8")
            argv = br.trial_stack_argv(PINNED, project=project, compose_file=compose, container=container)
            self.assertEqual(argv[-2:], ["--pull", "never"])
            self.assertIn('image: "%s"' % PINNED["mega2"], text)
            self.assertIn("pull_policy: never", text)
            self.assertIn("network_mode: bridge", text)
            self.assertNotIn("network_mode: none", text)
            with self.assertRaises(br.BackupError) as commented:
                br.require_pinned_images({"mega2": "mega2:latest # @sha256:" + ("ab" * 32)})
            self.assertEqual(commented.exception.code, "TRIAL_IMAGE_NOT_FIXED")
            with self.assertRaises(br.BackupError) as tagged:
                br.require_pinned_images({"mega2": "mega2:latest"})
            self.assertEqual(tagged.exception.code, "TRIAL_IMAGE_NOT_FIXED")
            path = Path(tmp) / "bound.tar.gz"
            write_bound(path)
            options = trial_options(path, tmp, FakeDocker())
            options["drivers"].pop("trial_image")
            err = io.StringIO()
            self.assertEqual(br.verify_command(options, out=io.StringIO(), err=err), 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "TRIAL_IMAGES_MISSING")

    def test_dl132_bound_trial_keeps_trial_dsn_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bound.tar.gz"
            write_bound(path)
            docker = FakeDocker()
            options = trial_options(path, tmp, docker, dsn=LIVE_DSN, pg_dsn=LIVE_DSN)
            err = io.StringIO()
            code = br.verify_command(options, out=io.StringIO(), err=err)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "TRIAL_TARGET_NOT_ISOLATED")
            self.assertEqual(docker.calls, [])
            missing = FakeDocker()
            options = trial_options(path, tmp, missing, trial_database_url=None)
            err2 = io.StringIO()
            self.assertEqual(br.verify_command(options, out=io.StringIO(), err=err2), 2)
            self.assertEqual(json.loads(err2.getvalue())["error"]["code"], "MISSING_VALUE")
            self.assertEqual(missing.calls, [])

    def test_dl132_malformed_readback_types_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bound.tar.gz"
            write_bound(path)
            missing_name = typed_readback()
            del missing_name["databases"]["mega2"]["datname"]
            err = io.StringIO()
            self.assertEqual(
                br.verify_command(trial_options(path, tmp, FakeDocker(readbacks=[missing_name, typed_readback()])), out=io.StringIO(), err=err),
                2,
            )
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "IDENTITY_READBACK_FAILED")
            integer_flag = typed_readback()
            integer_flag["databases"]["mega2"]["has_mst2_physical_identity_binding"] = 1
            integer_flag["has_mst2_physical_identity_binding"] = 1
            err2 = io.StringIO()
            self.assertEqual(
                br.verify_command(
                    trial_options(path, tmp, FakeDocker(readbacks=[integer_flag, integer_flag])),
                    out=io.StringIO(), err=err2,
                ),
                2,
            )
            self.assertEqual(json.loads(err2.getvalue())["error"]["code"], "IDENTITY_READBACK_FAILED")
            with self.assertRaises(br.BackupError) as caught:
                br.typed_identity_view({"databases": {"mega2": None}}, expected_databases=["mega2"])
            self.assertEqual(caught.exception.code, "IDENTITY_READBACK_FAILED")

    def test_dl132_cleanup_preserves_foreign_volume_and_cleans_owned_container(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bound.tar.gz"
            write_bound(path)

            class UnlabeledVolume(FakeDocker):
                def _compose(self, argv):
                    result = FakeDocker._compose(self, argv)
                    if "up" in argv:
                        for name in list(self.volume_info):
                            self.volume_info[name] = {}
                    return result

            unlabeled = UnlabeledVolume()
            err = io.StringIO()
            code = br.verify_command(trial_options(path, tmp, unlabeled), out=io.StringIO(), err=err)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "TRIAL_NAME_COLLISION")
            self.assertTrue(unlabeled.volumes)
            self.assertFalse(unlabeled.containers)
            self.assertFalse(any(call[:1] == ["compose"] and "down" in call for call in unlabeled.calls))

            class DownBoom(FakeDocker):
                def _compose(self, argv):
                    if "down" in argv:
                        raise OSError("offline")
                    return FakeDocker._compose(self, argv)

            boom = DownBoom()
            err2 = io.StringIO()
            self.assertEqual(br.verify_command(trial_options(path, tmp, boom), out=io.StringIO(), err=err2), 2)
            self.assertEqual(json.loads(err2.getvalue())["error"]["code"], "TRIAL_CLEANUP_FAILED")
            self.assertEqual(list((Path(tmp) / "trial").glob("dltest-trial-*")), [])

    def test_dl132_signals_and_late_interrupt_still_clean_owned_resources(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bound.tar.gz"
            write_bound(path)

            class SignalDocker(FakeDocker):
                def __init__(self):
                    super().__init__()
                    self.fired = False

                def run(self, argv, timeout=None, input=None):
                    command = _exec_command([str(part) for part in argv])
                    if not self.fired and command[:2] == ["vault", "write"]:
                        self.fired = True
                        os.kill(os.getpid(), signal.SIGTERM)
                    return FakeDocker.run(self, argv, timeout=timeout, input=input)

            docker = SignalDocker()
            with self.assertRaises(SystemExit) as caught:
                br.verify_command(trial_options(path, tmp, docker), out=io.StringIO(), err=io.StringIO())
            self.assertEqual(caught.exception.code, 128 + int(signal.SIGTERM))
            self.assertTrue(any(call[:1] == ["compose"] and "down" in call for call in docker.calls))
            self.assertEqual(docker.containers, set())
            self.assertEqual(docker.volumes, set())

            class LateSignal(FakeDocker):
                def __init__(self):
                    super().__init__()
                    self.live_digests = 0

                def run(self, argv, timeout=None, input=None):
                    argv = [str(part) for part in argv]
                    if argv == ["volume", "inspect", br.LIVE_DATA_VOLUME]:
                        self.live_digests += 1
                        if self.live_digests == 2:
                            os.kill(os.getpid(), signal.SIGTERM)
                    return FakeDocker.run(self, argv, timeout=timeout, input=input)

            late = LateSignal()
            with self.assertRaises(SystemExit) as late_caught:
                br.verify_command(trial_options(path, tmp, late), out=io.StringIO(), err=io.StringIO())
            self.assertEqual(late_caught.exception.code, 128 + int(signal.SIGTERM))
            self.assertEqual(late.containers, set())
            self.assertEqual(late.volumes, set())

    def test_dl132_sql_looking_member_names_restore_and_docs_keep_five_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "prod.tar.gz"
            br.write_archive(path, [
                {"name": "payload/objects/delete.json", "data": "{\"op\":\"delete\"}", "mode": 0o600},
                {"name": "payload/update-guide.md", "data": "UPDATE notes", "mode": 0o600},
                {"name": br.VAULT_MARKER_MEMBER, "data": VAULT_STATE, "mode": 0o600},
                {"name": br.PG_IDENTITY_FILE, "data": json.dumps(identity_document()), "mode": 0o600},
            ] + dump_members(identity_document()))
            docker = FakeDocker()
            out = io.StringIO()
            self.assertEqual(br.verify_command(trial_options(path, tmp, docker), out=out, err=io.StringIO()), 0, out.getvalue())
            self.assertTrue(json.loads(out.getvalue())["rollback_proven"])
            written = {_exec_command(call)[1] for call in docker.calls if _exec_command(call)[:1] == ["volume-write"]}
            self.assertIn("member:payload/objects/delete.json", written)
            self.assertIn("member:payload/update-guide.md", written)
        english = (ROOT / "docs" / "deployment.md").read_text(encoding="utf-8")
        chinese = (ROOT / "docs" / "deployment.zh.md").read_text(encoding="utf-8")
        self.assertIn("five contracted flags", english)
        self.assertIn("五个契约标志", chinese)
        self.assertIn("DL_TRIAL_IMAGES", english)
        self.assertIn("DL_TRIAL_IMAGES", chinese)
        self.assertIn("MEGA_BACKUP_TRIAL_DSN", english)
        self.assertIn("MEGA_BACKUP_TRIAL_DSN", chinese)
        self.assertIn("to_regprocedure", english)
        self.assertIn("to_regprocedure", chinese)
        self.assertIn("16384", english)
        self.assertIn("99999", english)
        self.assertNotIn("four contracted flags", english)
        self.assertNotIn("四个契约标志", chinese)

    def test_dl132_default_live_drift_and_site_adapter_carry_the_proof(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bound.tar.gz"
            write_bound(path)

            class LiveDrift(FakeDocker):
                def __init__(self):
                    super().__init__()
                    self.live_calls = 0

                def run(self, argv, timeout=None, input=None):
                    argv = [str(part) for part in argv]
                    if argv == ["volume", "inspect", br.LIVE_DATA_VOLUME]:
                        self.live_calls += 1
                        self.calls.append(argv)
                        return 0, json.dumps({"Name": br.LIVE_DATA_VOLUME, "digest": "d%d" % self.live_calls}), ""
                    return FakeDocker.run(self, argv, timeout=timeout, input=input)

            docker = LiveDrift()
            err = io.StringIO()
            code = br.verify_command(trial_options(path, tmp, docker), out=io.StringIO(), err=err)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "TRIAL_LIVE_CHANGED")
            self.assertEqual(docker.live_calls, 2)

            recorded = []

            def fake_run(command, **kwargs):
                recorded.append((list(command), kwargs.get("timeout"), kwargs.get("input"), kwargs.get("stdin")))
                binary = isinstance(kwargs.get("input"), (bytes, bytearray)) or kwargs.get("text") is not True

                class Result:
                    returncode = 0
                    stdout = b"ok" if binary else "ok"
                    stderr = b"" if binary else ""

                return Result()

            with mock.patch.dict(os.environ, {"MEGA_BACKUP_TRIAL_DSN": TRIAL_DSN, "DL_TRIAL_IMAGES": json.dumps(PINNED)}):
                bundle = br.site_drivers()
            self.assertTrue(bundle["check_live_volume"])
            self.assertIsNone(bundle["live_services"])
            self.assertEqual(bundle["images"], PINNED)
            self.assertEqual(bundle["trial_database_url"], TRIAL_DSN)
            with mock.patch("subprocess.run", side_effect=fake_run):
                rc, out, err_text = bundle["docker"].run(["exec", "-i", "cid", "volume-write", "member:x"], timeout=9, input=b"YQ==")
            self.assertEqual(rc, 0)
            self.assertEqual(recorded[0][2], b"YQ==")
            self.assertIn("exec 3<", Path(br.__file__).read_text(encoding="utf-8"))


class mock_environ:
    """Minimal `os.environ` patch context (keeps the module import-light)."""

    def __init__(self, **values):
        self.values = values
        self.saved = {}

    def __enter__(self):
        for key, value in self.values.items():
            self.saved[key] = os.environ.get(key)
            os.environ[key] = value
        return self

    def __exit__(self, *exc):
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        return False


if __name__ == "__main__":
    unittest.main()
