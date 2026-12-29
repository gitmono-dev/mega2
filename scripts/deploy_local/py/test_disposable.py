"""Full-disposable suite for the in-set adapter `dl_test_disposable`.

The public `./deploy-local.sh test --mode=full-disposable` route stays
UNKNOWN_SUBCOMMAND. A non-dry run allocates a private child directory, starts
an isolated `dltest-` Compose project, and removes only what this run created.
"""
from __future__ import annotations

import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

COMPOSE_RUNNER = None
HTTP_GET = None
HTTP_FETCH = None
SCHEMA_ROWS = None
REVIEW_OP = None
OCI_PROBE = None
RESIDUE_SCAN = None
PRODUCTION_READER = None

_ACTIVE = None
_CLEANUP_BUSY = False
_PENDING_SIGNAL = None


class DisposableError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def new_run_id():
    return "dltest-" + secrets.token_hex(6)


def schema_defaults():
    return {
        "schema": "public",
        "seed_rows": 0,
        "ports": {"postgres": 15433, "rustfs_api": 29000, "mega2_http": 8000, "web": 7001},
    }


def blank_schema_defaults(project):
    name = str(project or "")
    if not name.startswith("dltest-"):
        raise DisposableError("DISPOSABLE_PROJECT_REQUIRED", "blank schema stays inside dltest-")
    defaults = schema_defaults()
    return {
        "project": name,
        "schema": defaults["schema"],
        "database": "dltest_" + name.split("-", 1)[-1],
        "seed_rows": 0,
    }


def _parse_url(value):
    text = str(value or "").strip()
    if "://" not in text:
        return None
    parsed = urlparse(text)
    if not parsed.hostname:
        return None
    port = parsed.port
    if port is None:
        port = 443 if parsed.scheme == "https" else 80
    return {"host": parsed.hostname, "port": int(port), "url": text}


def _read_env_file(path):
    values = {}
    target = Path(path)
    if not target.is_file():
        return values
    for line in target.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def _read_json_file(path):
    target = Path(path)
    if not target.is_file():
        return {}
    document = json.loads(target.read_text(encoding="utf-8"))
    return document if isinstance(document, dict) else {}


def production_file_map(plan):
    production = dict((plan or {}).get("production") or {})
    targets = dict((plan or {}).get("targets") or {})
    config_dir = production.get("config_dir") or targets.get("config_dir") or (plan or {}).get("config_dir")
    files = {}
    if production.get("env_path"):
        files["env_path"] = production["env_path"]
    elif config_dir:
        files["env_path"] = str(Path(config_dir) / ".env")
    if production.get("state_path"):
        files["state_path"] = production["state_path"]
    elif config_dir:
        files["state_path"] = str(Path(config_dir) / "deploy-state.json")
    if production.get("sentinel_path"):
        files["sentinel_path"] = production["sentinel_path"]
    if production.get("external_row_path"):
        files["external_row_path"] = production["external_row_path"]
    return files


def resolve_production_inventory(plan):
    """Collect production hosts, ports and URLs from every effective source."""
    plan = plan or {}
    production = dict(plan.get("production") or {})
    database = dict(plan.get("database") or {})
    defaults = schema_defaults()
    ports = dict(defaults["ports"])
    ports.update({key: value for key, value in dict(plan.get("ports") or {}).items() if value is not None})
    ports.update({key: value for key, value in dict(production.get("ports") or {}).items() if value is not None})
    files = production_file_map(plan)
    env_values = _read_env_file(files["env_path"]) if files.get("env_path") else {}
    state = _read_json_file(files["state_path"]) if files.get("state_path") else {}
    inventory = {"hosts": {}, "ports": {}, "urls": {}, "published": [], "files": files, "observed": 0}

    def add_url(name, value):
        if not value:
            return
        parsed = _parse_url(value)
        if parsed is None:
            raise DisposableError("PRODUCTION_INVENTORY_UNRESOLVED", "unparseable production URL: " + name)
        inventory["urls"][name] = parsed
        inventory["hosts"][name] = parsed["host"]
        inventory["ports"][name] = parsed["port"]
        inventory["published"].append({"host": parsed["host"], "port": parsed["port"], "name": name})
        if not str(name).startswith("default."):
            inventory["observed"] += 1

    def add_host_port(name, host, port):
        if host:
            inventory["hosts"][name] = str(host)
            if not str(name).startswith("default."):
                inventory["observed"] += 1
        if port is None or str(port) == "":
            return
        try:
            number = int(port)
        except (TypeError, ValueError) as exc:
            raise DisposableError("PRODUCTION_INVENTORY_UNRESOLVED", "unparseable production port: " + name) from exc
        inventory["ports"][name] = number
        inventory["published"].append({"host": str(host or "127.0.0.1"), "port": number, "name": name})

    for key, value in dict(plan.get("targets") or {}).items():
        if value and key not in ("run_id", "intent_root", "config_dir", "ca_file", "timeout"):
            if "://" in str(value):
                add_url("target." + str(key), value)
    for key, value in dict(production.get("targets") or {}).items():
        if value and "://" in str(value):
            add_url("production.target." + str(key), value)
    for key in (
        "database_url", "object_url", "external_database_url", "external_admin_url",
        "external_export_url", "external_object_url", "public_url",
        "external_mega2_url", "external_megaui_url",
    ):
        add_url(key, production.get(key) or database.get(key) or plan.get(key))
    add_url("database.external_mega2_url", database.get("external_mega2_url") or plan.get("database.external_mega2_url"))
    add_url("database.external_url", database.get("external_url"))
    add_host_port(
        "database",
        production.get("database_host") or database.get("host"),
        production.get("database_port") or database.get("port") or database.get("external_port"),
    )
    add_host_port("objects", production.get("object_host"), production.get("object_port"))
    for key, value in dict(plan.get("ports") or {}).items():
        if value is not None:
            add_host_port("port." + str(key), "127.0.0.1", value)
    for key, value in dict(production.get("ports") or {}).items():
        if value is not None:
            add_host_port("production.port." + str(key), "127.0.0.1", value)
    for key, value in defaults["ports"].items():
        add_host_port("default." + str(key), "127.0.0.1", value)
    for key, value in env_values.items():
        upper = key.upper()
        if "://" in value:
            add_url("env." + key, value)
        elif upper.endswith("PORT"):
            host_key = key[: -len("PORT")] + "HOST" if key.upper().endswith("PORT") else ""
            host = env_values.get(host_key) or env_values.get(key.replace("PORT", "HOST")) or "127.0.0.1"
            add_host_port("env." + key, host, value)
        elif upper.endswith("HOST"):
            inventory["hosts"]["env." + key] = value
    state_ports = state.get("ports") if isinstance(state.get("ports"), dict) else {}
    for key, value in state_ports.items():
        add_host_port("state.port." + str(key), "127.0.0.1", value)
    if state.get("public_url"):
        add_url("state.public_url", state.get("public_url"))
    values = state.get("values") if isinstance(state.get("values"), dict) else {}
    if values.get("ports.mega2_http"):
        add_host_port("state.mega2_http", "127.0.0.1", values.get("ports.mega2_http"))
    if inventory["observed"] == 0:
        raise DisposableError("PRODUCTION_INVENTORY_UNRESOLVED", "production inventory is empty")
    return inventory


def production_endpoints(production):
    return resolve_production_inventory({"production": production or {}, "ports": (production or {}).get("ports") or {}})


def allocate_port(reserved):
    reserved = {int(port) for port in reserved}
    for _ in range(40):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
        sock.close()
        if port not in reserved:
            return port
    raise DisposableError("PRODUCTION_PORT_COLLISION", "no free local port outside the production inventory")


def fresh_credentials():
    return {
        "database_user": "dltest",
        "database_password": secrets.token_hex(12),
        "object_access_key": "dltest" + secrets.token_hex(6),
        "object_secret_key": secrets.token_hex(16),
        "redis_password": secrets.token_hex(8),
    }


def local_stand_ins(inventory, reserved=None, *, run_id):
    blank = blank_schema_defaults(run_id)
    reserved = set(reserved or [])
    reserved.update(int(item["port"]) for item in inventory.get("published") or [])
    ports = {}
    for name in ("postgres", "rustfs", "mega2", "web", "redis"):
        ports[name] = allocate_port(reserved)
        reserved.add(ports[name])
    return {
        "database": {
            "host": "127.0.0.1",
            "port": ports["postgres"],
            "database": blank["database"],
            "schema": blank["schema"],
        },
        "objects": {"host": "127.0.0.1", "port": ports["rustfs"]},
        "ports": ports,
        "credentials": fresh_credentials(),
    }


def stack_model(plan, run_id, stand_ins):
    blank = blank_schema_defaults(run_id)
    creds = stand_ins["credentials"]
    ports = stand_ins["ports"]
    db_url = "postgres://{user}:{password}@postgres:5432/{database}".format(
        user=creds["database_user"], password=creds["database_password"], database=blank["database"],
    )
    model = {
        "name": run_id,
        "services": {
            "postgres": {
                "image": "postgres:16",
                "environment": {
                    "POSTGRES_USER": creds["database_user"],
                    "POSTGRES_PASSWORD": creds["database_password"],
                    "POSTGRES_DB": blank["database"],
                },
                "ports": ["127.0.0.1:" + str(ports["postgres"]) + ":5432"],
                "volumes": [run_id + "-pg:/var/lib/postgresql/data"],
                "healthcheck": {"test": ["CMD-SHELL", "pg_isready -h 127.0.0.1 -U " + creds["database_user"] + " -d " + blank["database"]], "interval": "2s", "retries": 20, "start_period": "120s"},
            },
            "rustfs": {
                "image": "rustfs/rustfs:latest",
                "environment": {
                    "RUSTFS_ACCESS_KEY": creds["object_access_key"],
                    "RUSTFS_SECRET_KEY": creds["object_secret_key"],
                },
                "ports": ["127.0.0.1:" + str(ports["rustfs"]) + ":9000"],
                "volumes": [run_id + "-objects:/data"],
            },
            "redis": {
                "image": "redis:7",
                "healthcheck": {"test": ["CMD", "redis-cli", "-a", creds["redis_password"], "ping"],
                                "interval": "2s", "retries": 30},
                "command": ["redis-server", "--requirepass", creds["redis_password"]],
                "ports": ["127.0.0.1:" + str(ports["redis"]) + ":6379"],
            },
            "mega2": {
                "image": "genedna/mega2:latest",
                "command": ["service", "http", "--host", "0.0.0.0", "-p", "8000"],
                "environment": {
                    "MEGA_DATABASE__DB_TYPE": "postgres",
                    "MEGA_DATABASE__DB_URL": db_url,
                    "MEGA_OBJECT_STORAGE__STORAGE_TYPE": "s3compatible",
                    "MEGA_OBJECT_STORAGE__S3__REGION": "us-east-1",
                    "MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL": "http://rustfs:9000",
                    "MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID": creds["object_access_key"],
                    "MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY": creds["object_secret_key"],
                    "MEGA_OBJECT_STORAGE__S3__BUCKET": "dltest",
                    "MEGA_REDIS__URL": "redis://:" + creds["redis_password"] + "@redis:6379/0",
                },
                "ports": ["127.0.0.1:" + str(ports["mega2"]) + ":8000"],
                "depends_on": {name: {"condition": "service_healthy"}
                               for name in ("postgres", "redis", "rustfs-init")},
                "healthcheck": {"test": ["CMD", "curl", "-fsS", "http://127.0.0.1:8000/api/openapi.json"], "interval": "2s", "retries": 30},
            },
            "rustfs-init": {
                "image": "rustfs/rc:v0.1.38",
                "depends_on": ["rustfs"],
                "entrypoint": [
                    "/bin/sh", "-c",
                    "until /usr/bin/rc alias set local http://rustfs:9000 " + creds["object_access_key"] + " " + creds["object_secret_key"]
                    + " && /usr/bin/rc mb --ignore-existing local/dltest; do sleep 1; done; "
                    + "touch /tmp/bucket-ready && exec sleep infinity",
                ],
                "healthcheck": {"test": ["CMD-SHELL", "test -f /tmp/bucket-ready"],
                                "interval": "2s", "retries": 45},
            },
        },
        "volumes": {run_id + "-pg": {}, run_id + "-objects": {}},
        "networks": {run_id + "-net": {}},
    }
    if str(plan.get("mode") or "megaui") != "storage-only":
        model["services"]["megaui-next"] = {
            "image": "genedna/megaui:latest",
            "ports": ["127.0.0.1:" + str(ports["web"]) + ":3000"],
        }
    return model


def render_compose_yaml(model):
    return json.dumps(model, indent=2, sort_keys=True) + "\n"


def _compose_builder():
    try:
        from deploy_local.py import compose_gen
    except ImportError:
        import compose_gen
    return compose_gen.disposable_compose


def render_stack(plan, run_id, production, compose_builder=None):
    inventory = resolve_production_inventory(plan if isinstance(plan, dict) and "production" in plan else {
        "production": production or {},
        "mode": (plan or {}).get("mode") if isinstance(plan, dict) else "megaui",
        "database": (plan or {}).get("database") if isinstance(plan, dict) else {},
        "ports": (plan or {}).get("ports") if isinstance(plan, dict) else {},
        "targets": (plan or {}).get("targets") if isinstance(plan, dict) else {},
    })
    stand_ins = local_stand_ins(inventory, run_id=run_id)
    model = stack_model(plan if isinstance(plan, dict) else {"mode": "megaui"}, run_id, stand_ins)
    builder = compose_builder or _compose_builder()
    rendered_model = builder(model, production or {}, run_id, stand_ins)
    # The shared builder publishes host endpoints. Containers use service DNS.
    services = rendered_model["services"]
    for service in services.values():
        service["networks"] = [run_id + "-net"]
    services["mega2"]["ports"] = ["127.0.0.1:" + str(stand_ins["ports"]["mega2"]) + ":8000"]
    services["mega2"]["environment"].update({
        "MEGA_DATABASE__HOST": "postgres", "MEGA_DATABASE__PORT": "5432",
        "MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL": "http://rustfs:9000",
        "MEGA_STORAGE__HOST": "rustfs", "MEGA_STORAGE__PORT": "9000",
    })
    services["postgres"]["volumes"] = [run_id + "-pg:/var/lib/postgresql/data"]
    rendered = render_compose_yaml(rendered_model)
    assert_no_production_endpoints(rendered, production or {}, rendered_model, inventory)
    assert_no_port_collision(rendered_model, inventory)
    return rendered, rendered_model, stand_ins, inventory


def _published_endpoints(model):
    found = []
    for name, spec in dict((model or {}).get("services") or {}).items():
        if not isinstance(spec, dict):
            continue
        for item in spec.get("ports") or []:
            text = str(item)
            parts = text.split(":")
            if len(parts) == 3:
                found.append({"host": parts[0], "port": int(parts[1]), "name": name})
            elif len(parts) == 2 and parts[0].isdigit():
                found.append({"host": "127.0.0.1", "port": int(parts[0]), "name": name})
    return found


def assert_no_production_endpoints(rendered, production, model=None, inventory=None):
    inventory = inventory or resolve_production_inventory({"production": production or {}})
    published = _published_endpoints(model or {})
    reserved = {(item["host"], int(item["port"])) for item in inventory.get("published") or []}
    reserved_ports = {int(item["port"]) for item in inventory.get("published") or []}
    for item in published:
        if (item["host"], item["port"]) in reserved or item["port"] in reserved_ports:
            raise DisposableError("PRODUCTION_PORT_COLLISION", "disposable port collides with production")
    blob = rendered if isinstance(rendered, str) else json.dumps(rendered)
    for name, parsed in dict(inventory.get("urls") or {}).items():
        host = parsed.get("host")
        if host and host not in ("127.0.0.1", "localhost") and host in blob:
            raise DisposableError("PRODUCTION_ENDPOINT_LEAK", "rendered stack contains production host " + name)
    for key, host in dict(inventory.get("hosts") or {}).items():
        if host and host not in ("127.0.0.1", "localhost") and str(host) in blob:
            raise DisposableError("PRODUCTION_ENDPOINT_LEAK", "rendered stack contains production host " + key)
    for parsed in dict(inventory.get("urls") or {}).values():
        url = str(parsed.get("url") or "")
        if url and url in blob and parsed.get("host") not in ("127.0.0.1", "localhost", None):
            raise DisposableError("PRODUCTION_ENDPOINT_LEAK", "production URL survived in the rendered stack")
    return True


def assert_no_port_collision(model, inventory):
    reserved = {int(item["port"]) for item in inventory.get("published") or []}
    for item in _published_endpoints(model):
        if item["port"] in reserved:
            raise DisposableError("PRODUCTION_PORT_COLLISION", "published port is reserved")
    return True


def trim_suite(plan):
    mode = str((plan or {}).get("mode") or "megaui")
    features = (plan or {}).get("features") or {}
    skipped = []
    if mode == "storage-only":
        skipped.extend(["review.change_list", "review.push_queue"])
    if not features.get("oci"):
        skipped.append("disposable.oci")
    return skipped


class DockerConfig:
    """Ephemeral 0700 DOCKER_CONFIG. Entry failure rolls the directory back."""

    def __init__(self, project="dltest"):
        self.project = project
        self.path = None
        self.previous = None

    def __enter__(self):
        self.previous = os.environ.get("DOCKER_CONFIG")
        try:
            self.path = tempfile.mkdtemp(prefix="dltest-docker-")
            os.chmod(self.path, 0o700)
            config = Path(self.path) / "config.json"
            config.write_text("{}\n", encoding="utf-8")
            os.chmod(config, 0o600)
            os.environ["DOCKER_CONFIG"] = self.path
        except Exception:
            self._restore()
            raise
        return self

    def _restore(self):
        if self.previous is None:
            os.environ.pop("DOCKER_CONFIG", None)
        else:
            os.environ["DOCKER_CONFIG"] = self.previous
        if self.path and Path(self.path).exists():
            shutil.rmtree(self.path)
        if self.path and Path(self.path).exists():
            raise DisposableError("DOCKER_CONFIG_RESIDUE", "ephemeral DOCKER_CONFIG was not removed")
        self.path = None

    def __exit__(self, exc_type, exc, tb):
        self._restore()
        return False


def _runner():
    if str(os.environ.get("DL_DISPOSABLE_COMPOSE_STUB") or "") == "1" and COMPOSE_RUNNER is None:
        raise DisposableError("DISPOSABLE_STUB_REFUSED", "the compose stub is not a production runner")
    if str(os.environ.get("DL_DISPOSABLE_HOLD") or "") == "1" and COMPOSE_RUNNER is None:
        raise DisposableError("DISPOSABLE_HOLD_REFUSED", "hold is not available on the production runner")
    if COMPOSE_RUNNER is not None:
        return COMPOSE_RUNNER
    return default_compose_runner


def default_compose_runner(argv, *, cwd=None, env=None, timeout=60):
    proc = subprocess.run(
        ["docker", *list(argv)], cwd=cwd, env=env, timeout=timeout,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    return {"rc": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}


def stub_compose_runner(argv, *, cwd=None, env=None, timeout=60, log_path=None, fail_up=False, residue=None):
    row = {"argv": list(argv), "cwd": cwd}
    if log_path:
        with open(log_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(row) + "\n")
    if fail_up and list(argv)[:1] == ["up"]:
        return {"rc": 1, "stdout": "", "stderr": "up failed", "created": ["volume"]}
    if residue and list(argv)[:1] == ["down"]:
        return {"rc": 0, "stdout": "", "stderr": "", "residue": list(residue)}
    return {"rc": 0, "stdout": "", "stderr": ""}


class DisposableRun:
    def __init__(self, plan):
        self.plan = plan
        self.run_id = new_run_id()
        self.parent = None
        self.root = None
        self.allocated = False
        self.up_attempted = False
        self.initial_tables = None
        self.compose_path = None
        self.model = None
        self.stand_ins = None
        self.inventory = None
        self.cleanup_error = None
        self.before = None

    def cleanup(self):
        global _CLEANUP_BUSY
        if _CLEANUP_BUSY:
            return {"cleaned": False, "deferred": True}
        _CLEANUP_BUSY = True
        try:
            if not self.allocated or self.root is None:
                return {"cleaned": True, "residue": [], "error": None}
            down_rc = 0
            if self.up_attempted and self.compose_path and Path(self.compose_path).is_file():
                result = _runner()(
                    ["compose", "-p", self.run_id, "-f", str(self.compose_path), "down", "-v"],
                    cwd=str(self.root), timeout=60,
                )
                down_rc = int(result.get("rc", 1))
                if down_rc != 0:
                    self.cleanup_error = "compose down failed"
                    return {"cleaned": False, "residue": ["compose"], "error": self.cleanup_error}
            residue = residue_of(self)
            if residue:
                self.cleanup_error = "residue remains"
                return {"cleaned": False, "residue": residue, "error": self.cleanup_error}
            if self.compose_path and Path(self.compose_path).exists() and down_rc == 0:
                Path(self.compose_path).unlink()
            if self.root and Path(self.root).exists():
                shutil.rmtree(self.root)
            if self.root and Path(self.root).exists():
                return {"cleaned": False, "residue": [str(self.root)], "error": "work directory remains"}
            self.allocated = False
            return {"cleaned": True, "residue": [], "error": None}
        finally:
            _CLEANUP_BUSY = False


def residue_of(run):
    if RESIDUE_SCAN is not None:
        return list(RESIDUE_SCAN(run) or [])
    if not run.up_attempted:
        return []
    found = []
    proc = subprocess.run(
        ["docker", "ps", "-a", "--filter", "label=com.docker.compose.project=" + run.run_id, "--format", "{{.ID}}"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    if proc.returncode != 0:
        found.append("container-scan-failed")
    elif proc.stdout.strip():
        found.append("container")
    volumes = subprocess.run(
        ["docker", "volume", "ls", "--filter", "name=" + run.run_id, "--format", "{{.Name}}"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    if volumes.returncode != 0:
        found.append("volume-scan-failed")
    elif volumes.stdout.strip():
        found.append("volume")
    return found


def production_snapshot(plan):
    files = production_file_map(plan)
    snap = {}
    reader = PRODUCTION_READER
    for key, path in files.items():
        if reader is not None:
            snap[key] = reader(path)
        elif Path(path).is_file():
            snap[key] = Path(path).read_bytes()
        else:
            snap[key] = None
    return snap


def assert_production_unchanged(before, after):
    if before != after:
        raise DisposableError("PRODUCTION_POLLUTED", "production files changed")
    if not before:
        raise DisposableError("PRODUCTION_BASELINE_EMPTY", "production baseline is empty")
    return True


def _http_get(url):
    if HTTP_GET is not None:
        return HTTP_GET(url)
    status, _body = _http_fetch("GET", url, None)
    return status


def _http_fetch(method, url, body):
    try:
        return _http_exchange(method, url, body)
    except OSError as exc:
        raise DisposableError("DISPOSABLE_UNREACHABLE", type(exc).__name__) from exc


def _http_exchange(method, url, body):
    if HTTP_FETCH is not None:
        return HTTP_FETCH(method, url, body)
    if HTTP_GET is not None and method == "GET" and body is None:
        return HTTP_GET(url), b""
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=3) as response:
            return int(response.status), response.read()
    except urllib.error.HTTPError as exc:
        raw = exc.read() if hasattr(exc, "read") else b""
        return int(exc.code), raw
    except urllib.error.URLError as exc:
        raise DisposableError("DISPOSABLE_UNREACHABLE", str(exc.reason)) from exc


def _schema_count(run, query):
    creds = run.stand_ins["credentials"]
    database = blank_schema_defaults(run.run_id)["database"]
    result = _runner()(
        ["compose", "-p", run.run_id, "-f", str(run.compose_path), "exec", "-T", "postgres",
         "psql", "-U", creds["database_user"], "-d", database, "-tAc",
         query],
        cwd=str(run.root), timeout=30,
    )
    if int(result.get("rc", 1)) != 0:
        raise DisposableError("SCHEMA_PROBE_REQUIRED", "schema query failed")
    text = str(result.get("stdout") or "").strip()
    if not text.isdigit():
        raise DisposableError("SCHEMA_PROBE_REQUIRED", "schema query returned no count")
    return int(text)


def _case_blank_schema(plan, transport):
    run = (transport or {}).get("run")
    if run.initial_tables != 0:
        raise DisposableError("SCHEMA_NOT_BLANK", "no pre-start blank schema proof")
    rows = _schema_count(run, """
        SELECT (SELECT count(*) FROM public.git_repo)
             + (SELECT count(*) FROM public.access_token)
             + (SELECT count(*) FROM public.ssh_keys)
        WHERE EXISTS (SELECT 1 FROM public.seaql_migrations)
          AND EXISTS (SELECT 1 FROM public.queue_control)
    """)
    if rows:
        raise DisposableError("SCHEMA_NOT_CLEAN", "disposable business data is not empty")
    blank = blank_schema_defaults(run.run_id)
    return {"state": "pass", "database": blank["database"], "seed_rows": rows}


def _case_stand_ins(plan, transport):
    run = transport["run"]
    rendered = Path(run.compose_path).read_text(encoding="utf-8")
    assert_no_production_endpoints(rendered, plan.get("production") or {}, run.model, run.inventory)
    env = run.model["services"]["mega2"]["environment"]
    for key in (
        "MEGA_DATABASE__DB_URL", "MEGA_DATABASE__DB_TYPE",
        "MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID", "MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY",
        "MEGA_REDIS__URL",
    ):
        if key not in env:
            raise DisposableError("STANDIN_UNWIRED", key + " is missing")
    if run.model["services"]["mega2"].get("command") != ["service", "http", "--host", "0.0.0.0", "-p", "8000"]:
        raise DisposableError("STANDIN_UNWIRED", "mega2 command does not listen on 8000")
    if "rustfs-init" not in run.model["services"]:
        raise DisposableError("STANDIN_UNWIRED", "bucket initialization is missing")
    return {"wired": True}


def _case_runner_standalone(plan, transport):
    run = transport["run"]
    port = run.stand_ins["ports"]["mega2"]
    status = _http_get("http://127.0.0.1:" + str(port) + "/api/v1/status")
    if status != 200:
        alt = _http_get("http://127.0.0.1:" + str(port) + "/api/openapi.json")
        if alt != 200:
            raise DisposableError("DISPOSABLE_UNREACHABLE", "mega2 health probe failed")
    return {"status": 200}


def _default_oci(run):
    port = run.stand_ins["ports"]["mega2"]
    status, body = _http_fetch("GET", "http://127.0.0.1:" + str(port) + "/v2/", None)
    if status not in (200, 401):
        raise DisposableError("OCI_PROBE_FAILED", "registry did not answer /v2/")
    return {"registry": True, "status": status, "body": body.decode("utf-8", "replace") if isinstance(body, bytes) else str(body)}


def _default_review(kind, run):
    port = run.stand_ins["ports"]["mega2"]
    base = "http://127.0.0.1:" + str(port)
    if kind == "change_list":
        status, body = _http_fetch("POST", base + "/api/v1/cl/list", {"pagination": {"page": 1, "per_page": 1}})
    else:
        status, body = _http_fetch("GET", base + "/api/v1/push-queue/snapshot", None)
    if status != 200:
        raise DisposableError("REVIEW_PROBE_FAILED", kind + " was not observed")
    return {"kind": kind, "status": status, "body": body.decode("utf-8", "replace") if isinstance(body, bytes) else str(body)}


def _case_docker_config(plan, transport):
    with DockerConfig(plan.get("project") or "dltest"):
        probe = OCI_PROBE if OCI_PROBE is not None else _default_oci
        result = probe(transport["run"])
        if not result:
            raise DisposableError("OCI_PROBE_FAILED", "OCI operation was not observed")
    return {"oci": True}


def _case_review(kind):
    def run_case(plan, transport):
        probe = REVIEW_OP if REVIEW_OP is not None else _default_review
        result = probe(kind, transport["run"])
        if not result:
            raise DisposableError("REVIEW_PROBE_FAILED", kind + " was not observed")
        return {"review": kind}
    return run_case


class DisposableCase:
    def __init__(self, case, run, skip_reason=""):
        self.case = case
        self.group = "disposable"
        self.module = "core"
        self.title = case
        self.run = run
        self.skip_reason = skip_reason


def cases(plan):
    skipped = set(trim_suite(plan))
    rows = [
        ("disposable.blank_schema", _case_blank_schema),
        ("disposable.stand_ins", _case_stand_ins),
        ("disposable.runner_standalone", _case_runner_standalone),
        ("disposable.oci", _case_docker_config),
        ("review.change_list", _case_review("change_list")),
        ("review.push_queue", _case_review("push_queue")),
    ]
    out = []
    for name, fn in rows:
        reason = "trimmed" if name in skipped else ""
        out.append(DisposableCase(name, fn, reason))
    return out


def matrix(plan):
    rows = []
    for entry in cases(plan):
        rows.append({
            "case": entry.case,
            "decision": "SKIP" if entry.skip_reason else "run",
            "reason": entry.skip_reason,
        })
    return {"mode": "full-disposable", "dryRun": True, "cases": rows, "counts": {
        "run": sum(1 for row in rows if row["decision"] == "run"),
        "SKIP": sum(1 for row in rows if row["decision"] == "SKIP"),
    }}


def start_stack(plan, run_id=None):
    """Allocate a private child and start Compose. Never delete an unallocated path."""
    global _ACTIVE
    _runner()
    inventory = resolve_production_inventory(plan)
    run = DisposableRun(plan)
    run.inventory = inventory
    parent = Path(os.environ.get("DL_DISPOSABLE_ROOT") or tempfile.gettempdir())
    if parent.exists() and not parent.is_dir():
        raise DisposableError("DISPOSABLE_ROOT_INVALID", "disposable parent is not a directory")
    parent.mkdir(parents=True, exist_ok=True)
    child = parent / run.run_id
    if child.exists():
        raise DisposableError("DISPOSABLE_ROOT_INVALID", "disposable child already exists")
    run.parent = parent
    run.root = child
    try:
        # Publish ownership only after exclusive mkdir succeeds.
        previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM})
        try:
            child.mkdir(mode=0o700)
            run.allocated = True
            _ACTIVE = run
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
        run.before = production_snapshot(plan)
        rendered, model, stand_ins, inventory = render_stack(plan, run.run_id, plan.get("production") or {})
        run.model = model
        run.stand_ins = stand_ins
        run.inventory = inventory
        run.compose_path = child / "compose.json"
        run.compose_path.write_text(rendered, encoding="utf-8")
        runner = _runner()
        run.up_attempted = True
        up = ["compose", "-p", run.run_id, "-f", str(run.compose_path), "up", "-d"]
        try:
            result = runner(up + ["--wait", "--wait-timeout", "90", "postgres"], cwd=str(child), timeout=150)
            if int(result.get("rc", 1)) != 0:
                raise DisposableError("COMPOSE_UP_FAILED", "postgres did not become healthy")
            run.initial_tables = SCHEMA_ROWS(run) if SCHEMA_ROWS else _schema_count(
                run, "select count(*) from pg_catalog.pg_tables where schemaname = 'public'")
            if run.initial_tables != 0:
                raise DisposableError("SCHEMA_NOT_BLANK", "disposable schema is not empty")
            result = runner(up, cwd=str(child), timeout=180)
            if int(result.get("rc", 1)) != 0:
                raise DisposableError("COMPOSE_UP_FAILED", "compose up failed")
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise DisposableError("COMPOSE_UP_FAILED", type(exc).__name__) from exc
        _wait_ready(run)
        return run
    except BaseException:
        run.cleanup()
        raise


def _wait_ready(run):
    port = run.stand_ins["ports"]["mega2"]
    deadline = time.monotonic() + 120
    last = None
    while time.monotonic() < deadline:
        try:
            status = _http_get("http://127.0.0.1:" + str(port) + "/api/openapi.json")
            if status == 200:
                return
            alt = _http_get("http://127.0.0.1:" + str(port) + "/api/v1/status")
            if alt == 200:
                return
            last = status
        except DisposableError as exc:
            last = exc.message
        except OSError as exc:
            last = type(exc).__name__
        time.sleep(0.5)
    raise DisposableError("DISPOSABLE_NOT_READY", "mega2 did not become ready: " + str(last))


def stop_stack(run):
    return run.cleanup()


def _install_signals(run):
    global _ACTIVE, _PENDING_SIGNAL
    _ACTIVE = run
    _PENDING_SIGNAL = None
    previous = {}

    def handler(signum, _frame):
        global _PENDING_SIGNAL
        if _CLEANUP_BUSY:
            _PENDING_SIGNAL = signum
            return
        if _ACTIVE is not None:
            _ACTIVE.cleanup()
        raise SystemExit(128 + signum)

    for name in ("SIGINT", "SIGTERM"):
        number = getattr(signal, name)
        previous[number] = signal.signal(number, handler)
    return previous


def _restore_signals(previous):
    for number, handler in previous.items():
        signal.signal(number, handler)


def execute(plan, *, dry_run=False, transport=None, stream=None):
    global _ACTIVE
    if dry_run:
        return matrix(plan)
    run = None
    previous = None
    results = []
    before = production_snapshot(plan)
    previous = _install_signals(None)
    try:
        try:
            run = start_stack(plan)
        except DisposableError as exc:
            results.append({"case": "disposable.start", "status": "fail", "detail": exc.message})
            run = _ACTIVE if isinstance(_ACTIVE, DisposableRun) else None
        context = {"run": run, "http": transport}
        if run is None or any(row.get("case") == "disposable.start" for row in results):
            entries = []
        else:
            entries = cases(plan)
        for entry in entries:
            if entry.skip_reason:
                results.append({"case": entry.case, "status": "skip"})
                continue
            try:
                entry.run(plan, context)
                results.append({"case": entry.case, "status": "pass"})
            except Exception as exc:  # noqa: BLE001
                results.append({"case": entry.case, "status": "fail", "detail": str(exc)})
    finally:
        cleanup = {"cleaned": True, "residue": [], "error": None}
        if run is not None:
            cleanup = run.cleanup()
        if run is None and isinstance(_ACTIVE, DisposableRun) and _ACTIVE.allocated:
            cleanup = _ACTIVE.cleanup()
        if previous is not None:
            _restore_signals(previous)
    after = production_snapshot(plan)
    pollution = None
    baseline = run.before if run is not None and run.before else before
    try:
        if baseline:
            assert_production_unchanged(baseline, after)
        else:
            raise DisposableError("PRODUCTION_BASELINE_EMPTY", "production baseline is empty")
    except DisposableError as exc:
        pollution = exc.message
        results.append({"case": "disposable.production_unchanged", "status": "fail", "detail": exc.message})
    else:
        results.append({"case": "disposable.production_unchanged", "status": "pass"})
    if cleanup.get("residue") or cleanup.get("error"):
        results.append({"case": "disposable.zero_residue", "status": "fail", "detail": cleanup.get("error") or "residue"})
    else:
        results.append({"case": "disposable.zero_residue", "status": "pass"})
    failed = any(row["status"] == "fail" for row in results)
    summary = {
        "mode": "full-disposable",
        "status": "fail" if failed or pollution else "pass",
        "cases": results,
        "counts": {
            "pass": sum(1 for row in results if row["status"] == "pass"),
            "fail": sum(1 for row in results if row["status"] == "fail"),
            "skipped": sum(1 for row in results if row["status"] == "skip"),
            "manual": 0,
        },
        "cleanup": cleanup,
        "run_id": None if run is None else run.run_id,
    }
    if stream is not None:
        stream.write(json.dumps(summary, sort_keys=True) + "\n")
    pending = _PENDING_SIGNAL
    _ACTIVE = None
    if pending:
        raise SystemExit(128 + pending)
    return summary
